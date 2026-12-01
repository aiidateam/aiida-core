###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Package for node ORM classes."""

from __future__ import annotations

import datetime
import logging
import re
import typing as t
from abc import ABCMeta
from collections.abc import Iterator
from functools import cached_property, wraps
from uuid import UUID

import pydantic as pdt
from pydantic_core import PydanticUndefined
from typing_extensions import Self

from aiida.common import exceptions
from aiida.common.lang import classproperty, super_check, type_check
from aiida.common.links import LinkType
from aiida.common.log import AIIDA_LOGGER
from aiida.manage import get_manager
from aiida.orm.cli.node import NodeCliCreateSpec
from aiida.orm.computers import Computer
from aiida.orm.decorators import column
from aiida.orm.decorators.attributes import attributes_column, iter_attributes
from aiida.orm.entities import Entity, EntityCollection
from aiida.orm.extras import EntityExtras
from aiida.orm.models.adapters import EntityPkAdapter
from aiida.orm.models.node import NodeModelsNamespace
from aiida.orm.nodes.attributes import NodeAttributes
from aiida.orm.nodes.caching import NodeCaching
from aiida.orm.nodes.comments import NodeComments
from aiida.orm.nodes.links import NodeLinks
from aiida.orm.qb_fields import QbField
from aiida.orm.querybuilder import QueryBuilder
from aiida.orm.users import User
from aiida.orm.utils.node import (
    get_query_type_from_type_string,
    get_type_string_from_class,
)

if t.TYPE_CHECKING:
    from importlib_metadata import EntryPoint

    from aiida.common.log import AiidaLoggerType
    from aiida.orm.implementation import StorageBackend
    from aiida.orm.implementation.nodes import BackendNode
    from aiida.orm.nodes.repository import NodeRepository

__all__ = ('Node',)

_NodeT = t.TypeVar('_NodeT', bound='Node')


class NodeCollection(EntityCollection[_NodeT], t.Generic[_NodeT]):
    """The collection of nodes."""

    collection_type: t.ClassVar[str] = 'nodes'

    def get_one_by_identifier(self, identifier: object) -> _NodeT:
        """Get a single node by its identifier.

        :param identifier: the primary key or label of the node to get
        :return: the node instance
        """
        if isinstance(identifier, int):
            return self.get(pk=identifier)
        if isinstance(identifier, str):
            return self.get(label=identifier)
        raise TypeError('Identifier must be an int or str')

    def delete(self, pk: int) -> None:
        """Delete a `Node` from the collection with the given id

        :param pk: the node id
        """
        node = self.get(id=pk)

        if not node.is_stored:
            return

        if node.base.links.get_incoming().all():
            msg = f'cannot delete Node<{node.pk}> because it has incoming links'
            raise exceptions.InvalidOperation(msg)

        if node.base.links.get_outgoing().all():
            msg = f'cannot delete Node<{node.pk}> because it has outgoing links'
            raise exceptions.InvalidOperation(msg)

        self._backend.nodes.delete(pk)

    def iter_repo_keys(
        self, filters: dict | None = None, subclassing: bool = True, batch_size: int = 100
    ) -> Iterator[str]:
        """Iterate over all repository object keys for this ``Node`` class

        .. note:: keys will not be deduplicated, wrap in a ``set`` to achieve this

        :param filters: Filters for the node query
        :param subclassing: Whether to include subclasses of the given class
        :param batch_size: The number of nodes to fetch data for at once
        """
        from aiida.repository import Repository

        query = QueryBuilder(backend=self.backend)
        query.append(self.entity_type, subclassing=subclassing, filters=filters, project=['repository_metadata'])
        for (metadata,) in query.iterall(batch_size=batch_size):
            for key in Repository.flatten(metadata).values():
                if key is not None:
                    yield key

    @staticmethod
    def _entity_base_cls() -> type[Node]:
        return Node


class NodeBase:
    """A namespace for node related functionality, that is not directly related to its user-facing properties."""

    def __init__(self, node: Node) -> None:
        """Construct a new instance of the base namespace."""
        self._node = node

    @cached_property
    def repository(self) -> NodeRepository:
        """Return the repository for this node."""
        from aiida.orm.nodes.repository import NodeRepository

        return NodeRepository(self._node)

    @cached_property
    def caching(self) -> NodeCaching:
        """Return an interface to interact with the caching of this node."""
        return self._node._CLS_NODE_CACHING(self._node)

    @cached_property
    def comments(self) -> NodeComments:
        """Return an interface to interact with the comments of this node."""
        return NodeComments(self._node)

    @cached_property
    def attributes(self) -> NodeAttributes:
        """Return an interface to interact with the attributes of this node."""
        return NodeAttributes(self._node)

    @cached_property
    def extras(self) -> EntityExtras:
        """Return an interface to interact with the extras of this node."""
        return EntityExtras(self._node)

    @cached_property
    def links(self) -> NodeLinks:
        """Return an interface to interact with the links of this node."""
        return self._node._CLS_NODE_LINKS(self._node)


class AbstractNodeMeta(ABCMeta):
    """Some python black magic to set correctly the logger also in subclasses."""

    def __new__(mcs, name, bases, namespace, **kwargs):
        new_cls = super().__new__(mcs, name, bases, namespace, **kwargs)
        new_cls._logger = logging.getLogger(f'{namespace["__module__"]}.{name}')
        return new_cls


_P = t.ParamSpec('_P')


def with_final_attribute_default_settings(
    init: t.Callable[t.Concatenate[Node, _P], None],
) -> t.Callable[t.Concatenate[Node, _P], None]:
    """Apply attribute defaults after the outermost constructor finishes."""

    @wraps(init)
    def wrapper(self: Node, *args: _P.args, **kwargs: _P.kwargs) -> None:
        outermost = not getattr(self, '_node_initializing', False)

        if outermost:
            self._node_initializing = True

        try:
            init(self, *args, **kwargs)

            if outermost:
                self._set_attribute_defaults()
        finally:
            if outermost:
                del self._node_initializing

    return wrapper


class Node(Entity['BackendNode', NodeCollection['Node']], metaclass=AbstractNodeMeta):
    """Base class for all nodes in AiiDA.

    Stores attributes starting with an underscore.

    Caches files and attributes before the first save, and saves everything
    only on store(). After the call to store(), attributes cannot be changed.

    Only after storing (or upon loading from uuid) extras can be modified
    and in this case they are directly set on the db.

    In the plugin, also set the _plugin_type_string, to be set in the DB in
    the 'type' field.
    """

    identity_field = 'uuid'

    models: NodeModelsNamespace[Self] = NodeModelsNamespace()
    _cli_expose_extra_attributes: t.ClassVar[bool] = False

    _extra_attributes_pattern: t.ClassVar[str] = ''

    _attributes_model_config: pdt.ConfigDict

    _CLS_CLI_SPEC = NodeCliCreateSpec
    _CLS_COLLECTION = NodeCollection['Node']
    _CLS_NODE_LINKS = NodeLinks
    _CLS_NODE_CACHING = NodeCaching

    __plugin_type_string: t.ClassVar[str]
    __query_type_string: t.ClassVar[str]

    # This will be set by the metaclass call but we set default
    _logger: AiidaLoggerType = AIIDA_LOGGER

    # A set of attribute names that are declared for this node class.
    _declared_attributes: frozenset[str] = frozenset()

    # A tuple of attribute names that can be updated even after node is stored
    # Requires Sealable mixin, but needs empty tuple for base class
    _updatable_attributes: tuple[str, ...] = ()

    # A tuple of attribute names that will be ignored when creating the hash.
    _hash_ignored_attributes: tuple[str, ...] = ()

    # Flag that determines whether the class can be cached.
    _cachable = False

    # Flag that determines whether the class can be stored.
    _storable = False
    _unstorable_message = 'only Data, WorkflowNode, CalculationNode or their subclasses can be stored'

    @with_final_attribute_default_settings
    def __init__(
        self,
        *,
        label: str = '',
        description: str = '',
        extras: dict | None = None,
        node_type: str | None = None,
        process_type: str | None = None,
        ctime: datetime.datetime | None = None,
        mtime: datetime.datetime | None = None,
        computer: Computer | None = None,
        user: User | None = None,
        repository_metadata: dict | None = None,
        files: dict[str, t.Callable[[], t.BinaryIO | None]] | None = None,
        backend: StorageBackend | None = None,
        **attribute_kwargs: t.Any,
    ) -> None:
        backend = backend or get_manager().get_profile_storage()

        if computer is not None and not computer.is_stored:
            raise ValueError('the computer is not stored')

        backend_computer = computer.backend_entity if computer else None

        user = user or backend.default_user
        if user is None:
            raise ValueError('the default user is not set in the backend')

        if node_type is not None and node_type != self.class_node_type:
            msg = f'provided node_type `{node_type}` does not match the class node type `{self.class_node_type}`'
            raise ValueError(msg)

        self._backend_entity = backend.nodes.create(
            label=label,
            description=description,
            node_type=self.class_node_type,
            process_type=process_type,
            ctime=ctime,
            mtime=mtime,
            user=user.backend_entity,
            computer=backend_computer,
        )

        if extras:
            self.base.extras.set_many(extras)

        if attribute_kwargs:
            self._set_unhandled_attributes(attribute_kwargs)

        if files:
            self._attach_files(files, repository_metadata)

    def __init_subclass__(cls, **kwargs: t.Any) -> None:
        super().__init_subclass__(**kwargs)

        # Initialize the set of declared attributes for the subclass.
        cls._declared_attributes = frozenset(iter_attributes(cls))

        # Wrap the __init__ method to append default setting to sub-constructors
        init = cls.__dict__.get('__init__')
        if init is not None:
            cls.__init__ = with_final_attribute_default_settings(init)  # type: ignore

    def __eq__(self, other: t.Any) -> bool:
        """Fallback equality comparison by uuid (can be overwritten by specific types)"""
        if isinstance(other, Node) and self.uuid == other.uuid:
            return True
        return super().__eq__(other)

    def __hash__(self) -> int:
        """Python-Hash: Implementation that is compatible with __eq__"""
        return int(UUID(self.uuid))

    def __repr__(self) -> str:
        return f'<{type(self).__name__}: {self!s}>'

    def __str__(self) -> str:
        if not self.is_stored:
            return f'uuid: {self.uuid} (unstored)'

        return f'uuid: {self.uuid} (pk: {self.pk})'

    def __copy__(self) -> t.NoReturn:
        """Copying a Node is not supported in general, but only for the Data sub class."""
        raise exceptions.InvalidOperation('copying a base Node is not supported')

    def __deepcopy__(self, memo: t.Any) -> Self:
        """Reject deep copying unless a subclass implements it."""
        raise exceptions.InvalidOperation('deep copying a base Node is not supported')

    @column(
        updatable=True,
        model_field_info=pdt.fields.FieldInfo(default=''),
    )
    def label(self) -> str:
        """The label of the node."""
        return self._backend_entity.label

    @label.setter
    def label(self, value: str) -> None:
        type_check(value, str)
        self._backend_entity.label = value

    @column(
        updatable=True,
        model_field_info=pdt.fields.FieldInfo(default=''),
    )
    def description(self) -> str:
        """The description of the node."""
        return self._backend_entity.description

    @description.setter
    def description(self, value: str) -> None:
        type_check(value, str)
        self._backend_entity.description = value

    @column(
        updatable=True,
        may_be_large=True,
        model_field_info=pdt.fields.FieldInfo(default_factory=dict),
        cli_exclude=True,
    )
    def extras(self) -> dict[str, t.Any]:
        """The extras of the node."""
        return self.base.extras.all

    @extras.setter
    def extras(self, value: dict[str, t.Any]) -> None:
        type_check(value, dict)
        self.base.extras.reset(value)

    @attributes_column
    def attributes(self) -> dict[str, t.Any]:
        """The attributes of the node."""
        return self.base.attributes.all

    @attributes.setter
    def attributes(self, value: dict[str, t.Any]) -> None:
        type_check(value, dict)
        self.base.attributes.reset(value)

    @column(
        may_be_large=True,
        model_field_info=pdt.fields.FieldInfo(default_factory=dict),
        cli_exclude=True,
    )
    def repository_metadata(self) -> dict[str, t.Any]:
        """The repository metadata of the node."""
        return self.base.repository.metadata

    @column(
        readonly=True,
        model_field_info=pdt.fields.FieldInfo(annotation=UUID),
    )
    def uuid(self) -> str:
        """The UUID of the node."""
        return self._backend_entity.uuid

    @column(
        required_once_stored=True,
        cli_exclude=True,
    )
    def node_type(self) -> str | None:
        """The type of the node."""
        return self._backend_entity.node_type

    @node_type.setter
    def node_type(self, value: str | None) -> None:
        type_check(value, str)
        assert value is not None, 'node_type cannot be set to None'
        self._backend_entity.node_type = value

    @column(cli_exclude=True)
    def process_type(self) -> str | None:
        """The process type of the node."""
        return self._backend_entity.process_type

    @process_type.setter
    def process_type(self, value: str | None) -> None:
        """Set the node process type."""
        if value is not None:
            type_check(value, str)
        self._backend_entity.process_type = value

    @column(
        cli_exclude=True,
        required_once_stored=True,
        model_field_info=pdt.fields.FieldInfo(
            title='Creation time',
        ),
    )
    def ctime(self) -> datetime.datetime | None:
        """The creation time of the node."""
        return self._backend_entity.ctime

    @ctime.setter
    def ctime(self, value: datetime.datetime | None) -> None:
        type_check(value, datetime.datetime)
        assert value is not None, 'ctime cannot be set to None'
        self._backend_entity.ctime = value

    @column(
        cli_exclude=True,
        required_once_stored=True,
        model_field_info=pdt.fields.FieldInfo(
            title='Last Modification Time',
        ),
    )
    def mtime(self) -> datetime.datetime | None:
        """The last modification time of the node."""
        return self._backend_entity.mtime

    @mtime.setter
    def mtime(self, value: datetime.datetime | None) -> None:
        assert value is not None, 'mtime cannot be set to None'
        type_check(value, datetime.datetime)
        self._backend_entity.mtime = value

    @column(
        cli_exclude=True,
        model_field_info=pdt.fields.FieldInfo(
            description='The PK of the associated computer.',
        ),
        model_adapter=EntityPkAdapter(Computer),
    )
    def computer(self) -> Computer | None:
        """The computer associated with the node."""
        if self._backend_entity.computer:
            return Computer._from_backend_entity(self._backend_entity.computer)

        return None

    @computer.setter
    def computer(self, computer: Computer | None) -> None:
        if self.is_stored:
            raise exceptions.ModificationNotAllowed('cannot set the computer on a stored node')
        type_check(computer, Computer, allow_none=True)
        self._backend_entity.computer = None if computer is None else computer.backend_entity

    @column(
        cli_exclude=True,
        required_once_stored=True,
        model_field_info=pdt.fields.FieldInfo(
            description='The PK of the associated user.',
        ),
        model_adapter=EntityPkAdapter(User),
    )
    def user(self) -> User | None:
        """The user associated with the node."""
        return User._from_backend_entity(self._backend_entity.user)

    @user.setter
    def user(self, value: User | None) -> None:
        type_check(value, User)
        self._backend_entity.user = value.backend_entity

    @cached_property
    def base(self) -> NodeBase:
        """Return the node base namespace."""
        return NodeBase(self)

    @property
    def logger(self) -> AiidaLoggerType:
        """Return the logger configured for this Node."""
        return self._logger

    @classproperty
    def class_node_type(cls: type[_NodeT]) -> str:  # noqa: N805
        """Returns the node type of this node (sub) class."""
        return cls._plugin_type_string

    @classproperty
    def entry_point(cls: type[_NodeT]) -> EntryPoint | None:  # noqa: N805
        """Return the entry point associated this node class."""
        from aiida.plugins.entry_point import get_entry_point_from_class

        return get_entry_point_from_class(cls.__module__, cls.__name__)[1]

    @classmethod
    def _get_qb_field_factories(cls: type[_NodeT]) -> dict[str, t.Callable[[], QbField]]:
        """Return factories for the QueryBuilder fields declared by this node class."""

        factories = super()._get_qb_field_factories()
        factories.update({key: attribute._build_attribute_qb_field for key, attribute in iter_attributes(cls).items()})
        return factories

    def store(self) -> Self:
        """Store the node in the database while saving its attributes and repository directory.

        After being called attributes cannot be changed anymore! Instead, extras can be changed only AFTER calling
        this store() function.

        :note: After successful storage, those links that are in the cache, and for which also the parent node is
            already stored, will be automatically stored. The others will remain unstored.
        """

        if not self.is_stored:
            # Owned container children cannot be frozen independently of their ownership root.
            if getattr(self, '_container_owner', None) is not None:
                msg = 'owned container children cannot be stored independently; store the ownership root instead'
                raise exceptions.ModificationNotAllowed(msg)

            # Call `_validate_storability` directly and not in `_validate` in case sub class forgets to call the super.
            self._validate_storability()
            self._finalize()

            # Verify that parents are already stored. Raises if this is not the case.
            self._verify_are_parents_stored()

            # Clean the values on the backend node *before* computing the hash in `_get_same_node`. This will allow
            # us to set `clean=False` if we are storing normally, since the values will already have been cleaned
            self._backend_entity.clean_values()

            # Retrieve the cached node if ``should_use_cache`` returns True
            same_node = self.base.caching._get_same_node() if self.base.caching.should_use_cache() else None

            if same_node is not None:
                self._store_from_cache(same_node)
            else:
                self._store(clean=True)

            if self.backend.autogroup.is_to_be_grouped(self):
                group = self.backend.autogroup.get_or_create_group()
                group.add_nodes(self)

        return self

    def store_all(self) -> Self:
        """Store the node, together with all input links, atomically.

        Unstored nodes from cached incoming links will also be stored. The inputs and this node are stored inside a
        single backend transaction, so a failure rolls everything back instead of leaving partially stored inputs
        behind. Repository content written before the failure is not rolled back; it becomes unreferenced and is
        cleaned up by the regular storage maintenance.
        """
        if self.is_stored:
            msg = f'Node<{self.pk}> is already stored'
            raise exceptions.ModificationNotAllowed(msg)

        # For each node of a cached incoming link, check that all its incoming links are stored
        for link_triple in self.base.links.incoming_cache:
            link_triple.node._verify_are_parents_stored()

        with self.backend.transaction():
            for link_triple in self.base.links.incoming_cache:
                if not link_triple.node.is_stored:
                    link_triple.node.store()

            return self.store()

    def attach_file(self, fileobj: t.BinaryIO, *, filepath: str) -> None:
        """Attach a file to the repository of this node.

        Subclasses of `Node` may override this method, providing custom file handling that includes validation
        and/or attribute derivation, e.g., `ArrayData.set_array`, `SinglefileData.set_file`, etc.

        :param fileobj: the file-like object to store
        :param filepath: the path within the repository to store the file at
        """
        self.base.repository.put_object_from_filelike(fileobj, filepath)

    @classproperty
    def _plugin_type_string(cls: type[_NodeT]) -> str:  # noqa: N805
        """Return the plugin type string of this node class."""
        if not hasattr(cls, '__plugin_type_string'):
            cls.__plugin_type_string = get_type_string_from_class(cls.__module__, cls.__name__)
        return cls.__plugin_type_string

    @classproperty
    def _query_type_string(cls: type[_NodeT]) -> str:  # noqa: N805
        """Return the query type string of this node class."""
        if not hasattr(cls, '__query_type_string'):
            cls.__query_type_string = get_query_type_from_type_string(cls._plugin_type_string)
        return cls.__query_type_string

    @classproperty
    def _allows_extra_attributes(cls: type[_NodeT]) -> bool:  # noqa: N805
        config = cls.__dict__.get('_attributes_model_config')
        return config is not None and config.get('extra') == 'allow'

    def _attach_files(
        self,
        files: dict[str, t.Callable[[], t.BinaryIO | None]],
        repository_metadata: dict | None = None,
    ) -> None:
        """Attach repository files, optionally validated against expected repository metadata."""
        from aiida.orm.decorators.repo import iter_repo_sources

        for source in iter_repo_sources(type(self)).values():
            source.validate_files(files)

        if repository_metadata:
            import hashlib

            from aiida.common.hashing import chunked_file_hash
            from aiida.repository import Repository

            if not files:
                raise exceptions.ValidationError('got `repository_metadata` but no files provided')

            flattened_repo = Repository.flatten(repository_metadata)

        for filepath, fileobj_callable in (files or {}).items():
            fileobj = fileobj_callable()
            if fileobj is None:
                self.base.repository._repository.create_directory(filepath)  # empty directory
            else:
                if repository_metadata:
                    expected_hash = flattened_repo.get(filepath)
                    if expected_hash:
                        actual_hash = chunked_file_hash(fileobj, hashlib.sha256)
                        fileobj.seek(0)
                        if expected_hash != actual_hash:
                            msg = (
                                f'file hash mismatch for `{filepath}`; expected {expected_hash}, computed {actual_hash}'
                            )
                            raise exceptions.ValidationError(msg)
                self.attach_file(fileobj, filepath=filepath)
                fileobj.close()

    def _check_mutability_attributes(self, keys: list[str] | None = None) -> None:
        """Check if the entity is mutable and raise an exception if not.

        This is called from `NodeAttributes` methods that modify the attributes.

        :param keys: the keys that will be mutated, or all if None
        """
        if self.is_stored:
            raise exceptions.ModificationNotAllowed('the attributes of a stored entity are immutable')

    def _set_unhandled_attributes(self, attribute_kwargs: dict[str, t.Any]) -> None:
        """Set the attributes for the node, once validated."""
        self._validate_attributes(attribute_kwargs)

        for key, value in attribute_kwargs.items():
            if key in self._declared_attributes:
                setattr(self, key, value)
            elif self._validate_extra_attribute(key):
                self.base.attributes.set(key, value)
            else:
                msg = f'Unexpected attribute key: {key}'
                raise exceptions.ValidationError(msg)

    def _set_attribute_defaults(self) -> None:
        """Persist defaults for declared attributes that remain unset after initialization."""
        attributes = self.base.attributes.all.copy()
        defaults: dict[str, t.Any] = {}

        for name, attribute in iter_attributes(type(self)).items():
            if name in attributes:
                continue

            if not attribute.spec.persist_default:
                continue

            value = attribute.get_default(validated_data=attributes)
            if value is PydanticUndefined:
                continue

            defaults[name] = value
            attributes[name] = value

        if defaults:
            self.base.attributes.set_many(defaults)

    def _validate_extra_attribute(self, key: str) -> bool:
        """Check if extra attribute is valid.

        This is only ever false if the attribute key does not exist in an explicitly defined
        allowed extra keys, e.g., via pattern matching or a predefined set.
        """
        if self._extra_attributes_pattern:
            if re.match(self._extra_attributes_pattern, key) is None:
                return False
        return True

    @super_check
    def _validate(self) -> None:
        """Validate information stored in Node object.

        For the :py:class:`~aiida.orm.Node` base class, this check is always valid.
        Subclasses can override this method to perform additional checks
        and should usually call ``super()._validate()`` first!

        This method is called automatically before storing the node in the DB.
        Therefore, use :py:meth:`~aiida.orm.nodes.attributes.NodeAttributes.get()` and similar methods that
        automatically read either from the DB or from the internal attribute cache.

        :param storing: Whether the entity is being stored (default: False)
        """
        return None

    @classmethod
    def _validate_attributes(cls, attribute_kwargs: dict[str, t.Any]) -> None:
        """Validate the incoming attributes."""
        overlap = cls._declared_attributes & attribute_kwargs.keys()
        if overlap:
            msg = f'The following attributes must be handled in the {cls.__name__} constructor: {sorted(overlap)}'
            raise TypeError(msg)

        if not cls._allows_extra_attributes:
            msg = f'Extra attributes are not allowed on {cls.__name__}'
            raise TypeError(msg)

    def _validate_storability(self) -> None:
        """Verify that the current node is allowed to be stored.

        :raises `aiida.common.exceptions.StoringNotAllowed`: if the node does not match all requirements for storing
        """
        from aiida.plugins.entry_point import is_registered_entry_point

        if not self._storable:
            raise exceptions.StoringNotAllowed(self._unstorable_message)

        if not is_registered_entry_point(self.__module__, type(self).__name__, groups=('aiida.node', 'aiida.data')):
            msg = (
                f'class `{self.__module__}:{type(self).__name__}` does not have a registered entry point. '
                'Check that the corresponding plugin is installed '
                'and that the entry point shows up in `verdi plugin list`.'
            )
            raise exceptions.StoringNotAllowed(msg)

    def _store(self, clean: bool = True) -> Self:
        """Store the node in the database while saving its attributes and repository directory.

        :param clean: boolean, if True, will clean the attributes and extras before attempting to store
        """
        self.base.repository._store()

        links = self.base.links.incoming_cache
        self._backend_entity.store(links, clean=clean)

        self.base.links.incoming_cache = []
        self.base.caching.rehash()

        return self

    def _verify_are_parents_stored(self) -> None:
        """Verify that all `parent` nodes are already stored.

        :raise aiida.common.ModificationNotAllowed: if one of the source nodes of incoming links is not stored.
        """
        for link_triple in self.base.links.incoming_cache:
            if not link_triple.node.is_stored:
                msg = f'Cannot store because source node of link triple {link_triple} is not stored'
                raise exceptions.ModificationNotAllowed(msg)

    def _store_from_cache(self, cache_node: Node) -> None:
        """Store this node from an existing cache node.

        .. note::

            With the current implementation of the backend repository, which automatically deduplicates the content that
            it contains, we do not have to copy the contents of the source node. Since the content should be exactly
            equal, the repository will already contain it and there is nothing to copy. We simply replace the current
            ``repository`` instance with a clone of that of the source node, which does not actually copy any files.

        """
        from aiida.orm.utils.mixins import Sealable

        assert self.node_type == cache_node.node_type

        # Make sure the node doesn't have any RETURN links
        if cache_node.base.links.get_outgoing(link_type=LinkType.RETURN).all():
            raise ValueError('Cannot use cache from nodes with RETURN links.')

        self.label = cache_node.label
        self.description = cache_node.description

        # Make sure to reinitialize the repository instance of the clone to that of the source node.
        self.base.repository._copy(cache_node.base.repository)

        for key, value in cache_node.base.attributes.all.items():
            if key != Sealable.SEALED_KEY:
                self.base.attributes.set(key, value)

        self._store(clean=False)
        self._add_outputs_from_cache(cache_node)
        self.base.extras.set(self.base.caching.CACHED_FROM_KEY, cache_node.uuid)

    def _add_outputs_from_cache(self, cache_node: Node) -> None:
        """Replicate the output links and nodes from the cached node onto this node."""
        from aiida.orm import Data

        # Storing a cloned container root recreates its member links with the new UUIDs.
        for entry in cache_node.base.links.get_outgoing(link_type=LinkType.CREATE, include_container_members=False):
            assert isinstance(entry.node, Data)
            new_node = entry.node.clone()
            new_node.base.links.add_incoming(self, link_type=LinkType.CREATE, link_label=entry.link_label)
            new_node.store()

    # TODO check the use of this method carefully. What was the original reason for returning an empty string?

    def get_description(self) -> str:
        """Return a string with a description of the node.

        :return: a description string
        """
        return ''
