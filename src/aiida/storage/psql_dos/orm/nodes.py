###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""SqlAlchemy implementation of the `BackendNode` and `BackendNodeCollection` classes."""

import typing as t
from collections.abc import Iterable, Sequence
from contextlib import nullcontext
from datetime import datetime

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm.exc import NoResultFound
from typing_extensions import Self

from aiida.common import exceptions
from aiida.common.lang import override, type_check
from aiida.common.links import INPUT_LINK_TYPES, LinkType
from aiida.orm.implementation import BackendNode, BackendNodeCollection
from aiida.orm.implementation.nodes import BackendDataRecord
from aiida.orm.implementation.utils import clean_value, validate_attribute_extra_key
from aiida.storage.psql_dos.models import node as models
from aiida.storage.psql_dos.orm import entities
from aiida.storage.psql_dos.orm import utils as sqla_utils
from aiida.storage.psql_dos.orm.computers import SqlaComputer
from aiida.storage.psql_dos.orm.extras_mixin import ExtrasMixin
from aiida.storage.psql_dos.orm.users import SqlaUser

if t.TYPE_CHECKING:
    from aiida.orm.utils.links import LinkTriple


class SqlaNode(entities.SqlaModelEntity[models.DbNode], ExtrasMixin, BackendNode):
    """SQLA Node backend entity"""

    MODEL_CLASS = models.DbNode
    USER_CLASS = SqlaUser
    COMPUTER_CLASS = SqlaComputer
    LINK_CLASS = models.DbLink

    def __init__(
        self,
        backend,
        node_type,
        user,
        computer=None,
        process_type=None,
        label='',
        description='',
        ctime=None,
        mtime=None,
    ):
        """Construct a new `BackendNode` instance wrapping a new `DbNode` instance.

        :param backend: the backend
        :param node_type: the node type string
        :param user: associated `BackendUser`
        :param computer: associated `BackendComputer`
        :param label: string label
        :param description: string description
        :param ctime: The creation time as datetime object
        :param mtime: The modification time as datetime object
        """
        super().__init__(backend)

        arguments = {
            'node_type': node_type,
            'process_type': process_type,
            'user': user.bare_model,
            'label': label,
            'description': description,
        }

        type_check(user, self.USER_CLASS)

        if computer:
            type_check(computer, self.COMPUTER_CLASS, f'computer is of type {type(computer)}')
            arguments['dbcomputer'] = computer.bare_model

        if ctime:
            type_check(ctime, datetime, f'the given ctime is of type {type(ctime)}')
            arguments['ctime'] = ctime

        if mtime:
            type_check(mtime, datetime, f'the given mtime is of type {type(mtime)}')
            arguments['mtime'] = mtime

        self._model = sqla_utils.ModelWrapper(self.MODEL_CLASS(**arguments), backend)

    def clone(self):
        """Return an unstored clone of ourselves.

        :return: an unstored `BackendNode` with the exact same attributes and extras as self
        """
        arguments = {
            'node_type': self.model.node_type,
            'process_type': self.model.process_type,
            'user': self.model.user,
            'dbcomputer': self.model.dbcomputer,
            'label': self.model.label,
            'description': self.model.description,
            'attributes': self.model.attributes,
            'extras': self.model.extras,
        }

        clone = self.__class__.__new__(self.__class__)
        clone.__init__(self.backend, self.node_type, self.user)
        clone._model = sqla_utils.ModelWrapper(self.MODEL_CLASS(**arguments), self.backend)
        return clone

    @property
    def ctime(self):
        return self.model.ctime

    @property
    def mtime(self):
        return self.model.mtime

    @property
    def uuid(self):
        return str(self.model.uuid)

    @property
    def node_type(self):
        return self.model.node_type

    @property
    def process_type(self):
        return self.model.process_type

    @process_type.setter
    def process_type(self, value):
        self.model.process_type = value

    @property
    def data_record(self):
        model = self.model
        if model.data_type is None:
            return None
        return BackendDataRecord(
            data_type=model.data_type,
            data_version=model.data_version,
            data_schema_id=model.data_schema_id,
            content_hash=model.content_hash,
            hash_scheme=model.hash_scheme,
        )

    @data_record.setter
    def data_record(self, value):
        type_check(value, BackendDataRecord)
        model = self.model
        model.data_type = value.data_type
        model.data_version = value.data_version
        model.data_schema_id = value.data_schema_id
        model.content_hash = value.content_hash
        model.hash_scheme = value.hash_scheme

    @property
    def label(self):
        return self.model.label

    @label.setter
    def label(self, value):
        self.model.label = value

    @property
    def description(self):
        return self.model.description

    @description.setter
    def description(self, value):
        self.model.description = value

    @property
    def repository_metadata(self):
        return self.model.repository_metadata or {}

    @repository_metadata.setter
    def repository_metadata(self, value):
        self.model.repository_metadata = value

    @property
    def computer(self):
        try:
            return self.backend.computers.ENTITY_CLASS.from_dbmodel(self.model.dbcomputer, self.backend)
        except TypeError:
            return None

    @computer.setter
    def computer(self, computer):
        type_check(computer, self.COMPUTER_CLASS, allow_none=True)

        if computer is not None:
            computer = computer.bare_model

        self.model.dbcomputer = computer

    @property
    def user(self):
        return self.backend.users.ENTITY_CLASS.from_dbmodel(self.model.user, self.backend)

    @user.setter
    def user(self, user):
        type_check(user, self.USER_CLASS)
        self.model.user = user.bare_model

    def add_incoming(self, source, link_type, link_label):
        session = self.backend.get_session()

        type_check(source, SqlaNode)

        if not self.is_stored:
            raise exceptions.ModificationNotAllowed('node has to be stored when adding an incoming link')

        if not source.is_stored:
            raise exceptions.ModificationNotAllowed('source node has to be stored when adding a link from it')

        self._validate_link(source.pk, link_type)
        if link_type is LinkType.RETURN and _is_container_node_type(self.node_type):
            from aiida.storage.ownership import store_container_return_links

            assert source.pk is not None and self.pk is not None
            with self.backend.transaction():
                self._insert_link(source.pk, link_type, link_label)
                store_container_return_links(self.backend, workflow_id=source.pk, container_id=self.pk)
            return

        self._insert_link(source.pk, link_type, link_label)
        if not session.in_nested_transaction():
            session.commit()
        else:
            # Join the ambient transaction so the link rolls back together with it; the outermost transaction owns
            # the commit. The link row was already flushed by the savepoint in `_insert_link`.
            session.flush()

    def _validate_link(self, source_id: int | None, link_type: LinkType) -> None:
        """Validate an ordinary provenance link before staging any rows."""
        from aiida.storage import ownership as ownership_contract

        ownership_contract.validate_provenance_link_type(link_type)
        session = self.backend.get_session()

        # Process inputs may use an owned member without changing its ownership.
        if source_id is not None and link_type not in INPUT_LINK_TYPES:
            ownership_contract.assert_no_provenance_link_to_owned(
                session, self.MODEL_CLASS, endpoint_id=source_id, role='source'
            )
        if (target_id := self.pk) is not None:
            ownership_contract.assert_no_provenance_link_to_owned(
                session,
                self.MODEL_CLASS,
                endpoint_id=target_id,
                role='target',
                task_return_sources=(source_id,) if source_id is not None and link_type is LinkType.RETURN else (),
            )

    def _insert_link(self, source_id: int | None, link_type: LinkType, link_label: str) -> None:
        """Insert a previously validated link."""
        session = self.backend.get_session()

        try:
            with session.begin_nested():
                link = self.LINK_CLASS(input_id=source_id, output_id=self.pk, label=link_label, type=link_type.value)
                session.add(link)
        except SQLAlchemyError as exception:
            msg = f'failed to create the link: {exception}'
            raise exceptions.UniquenessError(msg) from exception

    def clean_values(self):
        self.model.attributes = clean_value(self.model.attributes)
        self.model.extras = clean_value(self.model.extras)

    @override
    def store(self, links: Sequence['LinkTriple'] | None = None, clean: bool = True) -> Self:
        if _is_container_node_type(self.node_type):
            msg = 'Cannot store a container with `BackendNode.store`: use `store_container_subtree`.'
            raise exceptions.IntegrityError(msg)
        return self._store_node(links, clean=clean)

    @override
    def store_container(self, links: Sequence['LinkTriple'] | None = None, *, clean: bool = True) -> Self:
        """Store a container row without committing the subtree transaction."""
        if not _is_container_node_type(self.node_type) or not self.backend.in_transaction:
            msg = 'Storing a container row requires a container node and an active subtree transaction.'
            raise exceptions.IntegrityError(msg)
        return self._store_node(links, clean=clean)

    def _store_node(self, links: Sequence['LinkTriple'] | None, *, clean: bool) -> Self:
        """Write a node row and its provenance links, joining the active transaction if present."""
        session = self.backend.get_session()

        if getattr(self.model, 'owner_id', None) is not None:
            msg = (
                'Cannot store an owned node independently: ownership references are created atomically '
                'with membership rows via `attach_membership`.'
            )
            raise exceptions.IntegrityError(msg)

        if clean:
            self.clean_values()

        inputs: dict[LinkType, set[int]] = {}
        containers: dict[LinkType, set[int]] = {}
        for source, kind, _ in links or ():
            if kind in INPUT_LINK_TYPES and (pk := source.pk) is not None:
                inputs.setdefault(kind, set()).add(pk)
                if _is_container_node_type(source.node_type):
                    containers.setdefault(kind, set()).add(pk)

        with self.backend.transaction() if containers else nullcontext():
            # Validate every link before staging the node: the ownership queries can autoflush pending rows.
            for source, kind, _ in links or ():
                self._validate_link(source.pk, kind)

            session.add(self.model)
            for source, kind, label in links or ():
                self._insert_link(source.pk, kind, label)

            if containers:
                from aiida.storage.ownership import store_container_input_links

                process_id = self.pk
                assert process_id is not None
                for kind, container_ids in containers.items():
                    store_container_input_links(
                        self.backend,
                        process_id=process_id,
                        container_ids=container_ids,
                        direct_input_ids=inputs[kind],
                        link_type=kind,
                    )

            if not session.in_nested_transaction():
                try:
                    session.commit()
                except SQLAlchemyError:
                    session.rollback()
                    raise
            else:
                # Make sure the new addition is flushed to, e.g., populate automatic primary keys.
                session.flush()

        return self

    @property
    def attributes(self):
        return self.model.attributes

    def get_attribute(self, key: str) -> t.Any:
        try:
            return self.model.attributes[key]
        except KeyError as exception:
            msg = f'attribute `{exception}` does not exist'
            raise AttributeError(msg) from exception

    def set_attribute(self, key: str, value: t.Any) -> None:
        validate_attribute_extra_key(key)

        if self.is_stored:
            value = clean_value(value)

        self.model.attributes[key] = value
        self._flush_if_stored({'attributes'})

    def set_attribute_many(self, attributes: dict[str, t.Any]) -> None:
        for key in attributes:
            validate_attribute_extra_key(key)

        if self.is_stored:
            attributes = {key: clean_value(value) for key, value in attributes.items()}

        for key, value in attributes.items():
            # We need to use the SQLA model, because otherwise the second iteration will refetch
            # what is in the database and we lose the initial changes.
            self.bare_model.attributes[key] = value
        self._flush_if_stored({'attributes'})

    def reset_attributes(self, attributes: dict[str, t.Any]) -> None:
        for key in attributes:
            validate_attribute_extra_key(key)

        if self.is_stored:
            attributes = clean_value(attributes)

        self.bare_model.attributes = attributes
        self._flush_if_stored({'attributes'})

    def delete_attribute(self, key: str) -> None:
        try:
            self.model.attributes.pop(key)
        except KeyError as exception:
            msg = f'attribute `{exception}` does not exist'
            raise AttributeError(msg) from exception
        else:
            self._flush_if_stored({'attributes'})

    def delete_attribute_many(self, keys: Iterable[str]) -> None:
        non_existing_keys = [key for key in keys if key not in self.model.attributes]

        if non_existing_keys:
            msg = f'attributes `{", ".join(non_existing_keys)}` do not exist'
            raise AttributeError(msg)

        for key in keys:
            self.bare_model.attributes.pop(key)

        self._flush_if_stored({'attributes'})

    def clear_attributes(self):
        self.model.attributes = {}
        self._flush_if_stored({'attributes'})

    def attributes_items(self) -> Iterable[tuple[str, t.Any]]:
        yield from self.model.attributes.items()

    def attributes_keys(self) -> Iterable[str]:
        yield from self.model.attributes.keys()


def _is_container_node_type(node_type: str | None) -> bool:
    """Return whether a backend ``node_type`` string identifies a container (no ORM import)."""
    from aiida.storage import ownership as ownership_contract

    # Closed container set: the shared storage identifier mapping is the single source of truth.
    return ownership_contract.is_container_node_type(node_type)


class SqlaNodeCollection(BackendNodeCollection):
    """The collection of Node entries."""

    ENTITY_CLASS: type[SqlaNode] = SqlaNode

    def create(self, **kwargs):
        return self.ENTITY_CLASS(backend=self._backend, **kwargs)

    def get(self, pk):
        session = self.backend.get_session()

        try:
            model = session.query(self.ENTITY_CLASS.MODEL_CLASS).filter_by(id=pk).one()
            return self.ENTITY_CLASS.from_dbmodel(model, self.backend)
        except NoResultFound:
            msg = f"Node with pk '{pk}' not found"
            raise exceptions.NotExistent(msg) from NoResultFound

    def delete(self, pk):
        from aiida.storage import ownership as ownership_contract

        session = self.backend.get_session()
        get_models = getattr(self.backend, '_ownership_models', None)

        try:
            row = session.query(self.ENTITY_CLASS.MODEL_CLASS).filter_by(id=pk).one()
        except NoResultFound:
            msg = f"Node with pk '{pk}' not found"
            raise exceptions.NotExistent(msg) from NoResultFound
        node_models = get_models() if get_models is not None else None
        if node_models is None:
            # Backends without the ownership schema cannot hold containers; keep historical behavior.
            try:
                session.delete(row)
                session.commit()
            except NoResultFound:
                msg = f"Node with pk '{pk}' not found"
                raise exceptions.NotExistent(msg) from NoResultFound
            return
        node_model, membership_model = node_models
        owned_by = getattr(row, 'owner_id', None)
        if owned_by is not None:
            msg = (
                f'Cannot delete node {pk} directly: it is an owned container member (owned by '
                f'{owned_by}). Expand the request to the full ownership unit '
                '(ownership root plus complete subtree) and delete it with explicit approval; '
                'owned members cannot be deleted independently.'
            )
            raise exceptions.IntegrityError(msg)
        members = session.query(membership_model).filter(membership_model.owner_id == pk).count()
        if members:
            msg = (
                f'Cannot delete node {pk} directly: it owns a container subtree ({members} '
                'membership row(s)). Expand the request to the full ownership unit (root plus '
                'complete subtree) and delete it with explicit approval; database cascades alone '
                'are not sufficient.'
            )
            raise exceptions.IntegrityError(msg)
        # Re-validate closure at execution: the set must still be ownership-closed.
        ownership_contract.validate_deletion_set(session, node_model, membership_model, [pk])
        try:
            session.delete(row)
            session.commit()
        except NoResultFound:
            msg = f"Node with pk '{pk}' not found"
            raise exceptions.NotExistent(msg) from NoResultFound
