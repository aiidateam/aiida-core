###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Containers of data nodes: :class:`DataList` and :class:`DataDict`.

Drafts retain the supplied nodes without claiming ownership. Storing the root
claims unstored members and freezes the subtree atomically. Membership is
separate from computational provenance; cloning creates new node identities
rather than copying provenance links.
"""

from __future__ import annotations

import contextlib
import copy
import io
import typing as t
from abc import abstractmethod
from collections.abc import Iterator, Mapping

from aiida.common import exceptions
from aiida.common.lang import override
from aiida.orm.nodes.caching import NodeCaching
from aiida.orm.nodes.data.data import Data
from aiida.orm.nodes.node import Node

if t.TYPE_CHECKING:
    from typing_extensions import Self

    from aiida.storage.ownership import OwnedContainerSpec

__all__ = ('DataContainer', 'DataDict', 'DataList')


@contextlib.contextmanager
def _joined_transaction(backend: t.Any) -> Iterator[None]:
    """Keep read-only lookups from leaving an open transaction that can block SQLite writers."""
    in_transaction = getattr(backend, 'in_transaction', False)
    begin = getattr(backend, 'transaction', None)
    if in_transaction or begin is None:
        yield
    else:
        with begin():
            yield


def stored_owner_id(node: Node) -> int | None:
    """Return the stored owner ID, or ``None`` for unstored nodes, standalone nodes or backends without ownership."""
    if not node.is_stored:
        return None
    get_models = getattr(node.backend, '_ownership_models', None)
    get_session = getattr(node.backend, 'get_session', None)
    if get_models is None or get_session is None:
        return None
    try:
        node_model, _ = get_models()
        with _joined_transaction(node.backend):
            row = get_session().query(node_model).filter(node_model.id == node.pk).one_or_none()
    except Exception:
        return None
    return getattr(row, 'owner_id', None) if row is not None else None


def is_owned(node: Node) -> bool:
    """Return whether ``node`` is an owned container child (in memory or stored).

    Draft memberships do not confer ownership. Check the in-memory owner of
    stored or materialized members, falling back to the stored ``owner_id``.
    """
    if getattr(node, '_container_owner', None) is not None:
        return True
    return stored_owner_id(node) is not None


def _owned_root(node: Node) -> Node | None:
    """Return the outermost in-memory owner of ``node`` or ``None`` if standalone."""
    seen: set[int] = set()
    current = node
    while True:
        owner = getattr(current, '_container_owner', None)
        if owner is None:
            return None if current is node else current
        if id(owner) in seen:  # defensive: ownership must be acyclic
            msg = 'container ownership cycle detected'
            raise exceptions.InvalidOperation(msg)
        seen.add(id(owner))
        current = owner


class DataContainer(Data):
    """Abstract base for container queries and type checks.

    Use :class:`DataList` or :class:`DataDict` to create a container.
    Draft members retain their identities. Store the ownership root to claim its
    unstored members, or use :meth:`clone` to make an independent copy.
    """

    _cachable = False
    _CLS_NODE_CACHING = ContainerCaching

    def initialize(self) -> None:
        """Initialize the in-memory state of a standalone, unmaterialized container."""
        super().initialize()
        self._container_owner: DataContainer | None = None
        self._container_materialized = False
        self._container_guard_armed = False
        self._container_recovery_snapshot: dict[str, dict[str, t.Any]] | None = None

    @property
    @abstractmethod
    def _container_kind(self) -> t.Literal['list', 'dict']:
        """Return the membership kind of this container (``'list'``/``'dict'``)."""
        raise NotImplementedError

    def _owns(self, child: Node) -> bool:
        return getattr(child, '_container_owner', None) is self

    def _owned_children(self) -> Iterator[Node]:
        """Yield the owned children in persisted position order."""
        return (child for _, child in self._iter_positioned() if self._owns(child))

    # -- in-memory membership primitives (implemented by subclasses) --

    @abstractmethod
    def _materialize_child(self, key: str | None, child: Node) -> None:
        """Record a copied or reloaded member (``key`` is ``None`` for lists)."""
        raise NotImplementedError

    @abstractmethod
    def _hashable_members(self) -> t.Any:
        """Return member content hashes without owner IDs or child UUIDs."""
        raise NotImplementedError

    def _iter_containers(self) -> Iterator[DataContainer]:
        """Yield this container and every nested owned container."""
        yield self
        for child in self._owned_children():
            if isinstance(child, DataContainer):
                yield from child._iter_containers()

    # -- loading / materialization --

    def _read_storage_records(self) -> list[tuple[int, str | None, int, str, bool]] | None:
        """Return ``(position, key, child_id, child_node_type, owned)`` tuples in iteration order.

        Return ``None`` if the backend does not support ownership.
        """
        get_models = getattr(self.backend, '_ownership_models', None)
        get_session = getattr(self.backend, 'get_session', None)
        if get_models is None or get_session is None:
            return None
        node_model, membership_model = get_models()
        with _joined_transaction(self.backend):
            session = get_session()
            owner_row = session.query(node_model).filter(node_model.id == self.pk).one_or_none()
            if owner_row is None:
                msg = f'container node with pk {self.pk} has no stored row'
                raise exceptions.NotExistent(msg)
            from aiida.storage import ownership as ownership_contract

            if ownership_contract.container_kind_for(owner_row.node_type) != self._container_kind:
                msg = (
                    f'Container-kind mismatch: node {self.pk} has type {owner_row.node_type!r}, '
                    f'which cannot be accessed as a {self._container_kind} container.'
                )
                raise exceptions.IntegrityError(msg)
            edge_rows = (
                session.query(membership_model)
                .filter(membership_model.owner_id == self.pk)
                .order_by(membership_model.position)
                .all()
            )
            child_ids = [edge.child_id for edge in edge_rows]
            child_rows = session.query(node_model).filter(node_model.id.in_(child_ids)).all() if child_ids else []
        by_id = {row.id: row for row in child_rows}
        edges: list[tuple[int, str | None, int, str, bool]] = []
        for edge in edge_rows:
            child_row = by_id.get(edge.child_id)
            if child_row is None:
                msg = f'membership edge of container {self.pk} references missing child {edge.child_id}'
                raise exceptions.IntegrityError(msg)
            edges.append((edge.position, edge.key, edge.child_id, child_row.node_type, child_row.owner_id == self.pk))
        return edges

    @staticmethod
    def _require_element_plugin(child_node_type: str) -> None:
        """Require the real plugin for typed access without mistaking a genuine base ``Data`` for a fallback."""
        from aiida.orm.nodes.data.data import Data as BaseData

        if child_node_type == BaseData.class_node_type:
            return
        base_path, _, _ = child_node_type.rpartition('.')
        base_path = base_path.rpartition('.')[0]
        if not base_path.startswith('data.'):
            return
        from aiida.common.exceptions import MissingEntryPointError
        from aiida.plugins.entry_point import load_entry_point

        try:
            load_entry_point('aiida.data', base_path.removeprefix('data.'))
        except MissingEntryPointError as exc:
            msg = (
                f'cannot load container element of type `{child_node_type}`: '
                f'the corresponding data plugin is not available: {exc}'
            )
            raise MissingEntryPointError(msg) from exc

    def _load_stored_child(self, child_id: int, child_node_type: str) -> Node:
        """Load a typed member from this container's backend."""
        from aiida.orm import QueryBuilder
        from aiida.orm.nodes.node import Node as OrmNode

        self._require_element_plugin(child_node_type)
        builder = QueryBuilder(backend=self.backend).append(OrmNode, filters={'id': child_id}, tag='child')
        try:
            child = builder.first(flat=True)
        except Exception as exc:
            msg = f'persisted container child id {child_id} could not be loaded: {exc}'
            raise exceptions.IntegrityError(msg) from exc
        if child is None or not isinstance(child, Data):
            msg = f'persisted container child id {child_id} is not an ownable node'
            raise exceptions.IntegrityError(msg)
        return child

    def _ensure_materialized(self) -> None:
        """Load stored members for typed access."""
        if getattr(self, '_container_materialized', False):
            return
        self._container_materialized = True
        if not self.is_stored:
            return
        edges = self._read_storage_records()
        if edges is None:
            return
        for _position, key, child_id, child_node_type, owned in edges:
            child = self._load_stored_child(child_id, child_node_type)
            if owned:
                child._container_owner = self  # type: ignore[attr-defined]
            self._materialize_child(key, child)

    def _container_root(self) -> DataContainer:
        """Return the outermost in-memory owner of this container (itself if standalone)."""
        root = _owned_root(self)
        return root if isinstance(root, DataContainer) else self

    @property
    @override
    def is_stored(self) -> bool:
        """Report whether the node is stored, recovering if an enclosing transaction rolled back."""
        owner = getattr(self, '_container_owner', None)
        if getattr(self, '_container_guard_armed', False) or owner is not None:
            self._container_root()._verify_outer_persisted()
        return super().is_stored

    def _verify_outer_persisted(self) -> None:
        """Disarm the enclosing-transaction guard, recovering the subtree if its rows are gone."""
        if not getattr(self, '_container_guard_armed', False):
            return
        if self.backend.in_transaction:
            return
        if not self.backend_entity.is_stored:
            self._container_guard_armed = False
            self._container_recovery_snapshot = None
            return
        try:
            with _joined_transaction(self.backend):
                self.backend.nodes.get(pk=self.backend_entity.id)
        except exceptions.NotExistent:
            snapshot = self._container_recovery_snapshot
            # Disarm before recovering: recovery mutates attributes, whose mutability checks consult
            # `is_stored`, which would otherwise re-enter this verification and recurse on nested subtrees.
            self._container_guard_armed = False
            self._container_recovery_snapshot = None
            if snapshot is not None:
                self._recover_subtree(self._collect_subtree(stored=True), snapshot)
        else:
            self._container_guard_armed = False
            self._container_recovery_snapshot = None

    # -- insertion / copy --

    def _require_mutable(self) -> None:
        """Raise if the stored (frozen) subtree may no longer be mutated."""
        self._ensure_materialized()
        if self.is_stored:
            msg = f'{self.__class__.__name__} with pk {self.pk} is stored and its membership is immutable'
            raise exceptions.ModificationNotAllowed(msg)

    @staticmethod
    def _validate_member(source: Node) -> Data:
        """Accept a data node without claiming ownership until storage."""
        if not isinstance(source, Data):
            msg = f'container elements must be data nodes or containers, got {type(source).__name__}'
            raise TypeError(msg)
        return source

    def __copy__(self) -> t.NoReturn:
        """Copying a container is not supported, use :meth:`clone` (copies must get new identities)."""
        msg = 'copying a container is not supported, use copy.deepcopy or call DataContainer.clone()'
        raise exceptions.InvalidOperation(msg)

    def __deepcopy__(self, memo: t.Any) -> Self:
        """Create a clone of the container by piping through to :meth:`clone`."""
        return self.clone()

    @override
    def clone(self) -> Self:
        """Recursively copy this container and its members with new node identities.

        Metadata follows :meth:`~aiida.orm.Data.clone`. The new root is standalone and
        no provenance or source-copy relationship is inherited.
        """
        return self._clone_subtree(set())

    def _clone_subtree(self, ancestors: set[str]) -> Self:
        if self.uuid in ancestors:
            msg = f'container ownership cycle detected at node {self.uuid}'
            raise exceptions.IntegrityError(msg)
        self._ensure_materialized()
        cloned = super().clone()
        cloned._container_materialized = True
        ancestors.add(self.uuid)
        try:
            for key, child in self._iter_positioned():
                child_copy = child._clone_subtree(ancestors) if isinstance(child, DataContainer) else child.clone()
                cloned._materialize_child(key, child_copy)
        finally:
            ancestors.remove(self.uuid)
        return cloned

    # -- subtree storage --

    def _collect_subtree(self, *, stored: bool = False) -> list[Node]:
        """Validate a draft and collect nodes to store, or collect owned nodes for rollback.

        Nodes are returned in post-order. The draft walk checks identities across the
        entire tree, including members that will be linked as stored references.
        """
        ordered: list[Node] = []
        visiting: set[str] = set()
        owners: dict[str, str] = {}

        def visit(node: Node) -> None:
            visiting.add(node.uuid)
            if isinstance(node, DataContainer):
                children = node._owned_children() if stored else (child for _, child in node._iter_positioned())
                for child in children:
                    if child.uuid in visiting:
                        msg = f'container ownership cycle detected at node {child.uuid}'
                        raise exceptions.IntegrityError(msg)
                    if child.uuid in owners:
                        msg = (
                            f'node {child.uuid} has multiple memberships in the proposed tree '
                            f'(containers {owners[child.uuid]} and {node.uuid}); use an explicit clone to repeat it'
                        )
                        raise exceptions.IntegrityError(msg)
                    owners[child.uuid] = node.uuid
                    if not stored and node._validate_member_for_store(child):
                        continue
                    visit(child)
            visiting.remove(node.uuid)
            ordered.append(node)

        visit(self)
        return ordered

    def _validate_member_for_store(self, child: Node) -> bool:
        """Validate a draft membership and return whether it is a stored reference."""
        if child.backend.profile.uuid != self.backend.profile.uuid:
            msg = 'all nodes of a container subtree must share the same storage backend'
            raise exceptions.ValidationError(msg)
        if child.is_stored:
            if is_owned(child):
                msg = f'node {child.uuid} is already owned by another container; insert an explicit clone instead'
                raise exceptions.IntegrityError(msg)
            if isinstance(child, DataContainer):
                msg = f'cannot insert stored node {child.uuid} here; insert an explicit clone instead'
                raise exceptions.IntegrityError(msg)
            return True
        if child.base.links.incoming_cache:
            msg = 'provenance links targeting owned container children are not supported'
            raise exceptions.ValidationError(msg)
        return False

    def _snapshot_subtree(self, subtree: list[Node]) -> dict[str, dict[str, t.Any]]:
        """Capture the recoverable in-memory/database state of every subtree node."""
        snapshot: dict[str, dict[str, t.Any]] = {}
        for node in subtree:
            bare_model = t.cast(t.Any, node.backend_entity).bare_model
            entry: dict[str, t.Any] = {
                'attributes': copy.deepcopy(node.base.attributes.all),
                'extras': copy.deepcopy(node.base.extras.all),
                'repository_metadata': copy.deepcopy(node.backend_entity.repository_metadata),
                'repository_content': node.base.repository.serialize_content(),
                'label': node.label,
                'description': node.description,
                'owner_id': getattr(bare_model, 'owner_id', None),
            }
            snapshot[node.uuid] = entry
        return snapshot

    @abstractmethod
    def _iter_positioned(self) -> Iterator[tuple[str | None, Node]]:
        """Yield ``(key, child)`` pairs in persisted position order (``key`` is ``None`` for lists)."""
        raise NotImplementedError

    def _container_store_specs(self, subtree: list[Node]) -> list[OwnedContainerSpec]:
        """Pass backend entities in nested-first order so the storage layer can resolve IDs after insertion."""
        from aiida.storage import ownership as ownership_contract

        to_store = {node.uuid for node in subtree}
        return [
            ownership_contract.OwnedContainerSpec(
                owner=container.backend_entity,
                members=[
                    ownership_contract.OwnedMemberSpec(
                        entity=child.backend_entity, position=position, key=key, reference=child.uuid not in to_store
                    )
                    for position, (key, child) in enumerate(container._iter_positioned())
                ],
                kind=container._container_kind,
            )
            for container in subtree
            if isinstance(container, DataContainer)
        ]

    def _recover_subtree(self, subtree: list[Node], snapshot: dict[str, dict[str, t.Any]]) -> None:
        """Restore the retained subtree to an editable state so storage can be retried.

        Database rollback does not undo repository writes; unreferenced objects are
        left for storage maintenance.
        """
        from aiida.manage import get_config_option
        from aiida.repository import Repository
        from aiida.repository.backend import SandboxRepositoryBackend

        get_session = getattr(self.backend, 'get_session', None)
        try:
            session = get_session() if callable(get_session) else None
        except Exception:
            session = None

        for node in subtree:
            state = snapshot.get(node.uuid)
            if state is None:
                continue
            node._container_owner = None  # type: ignore[attr-defined]
            bare_model = t.cast(t.Any, node.backend_entity).bare_model
            if session is not None:
                try:
                    session.expunge(bare_model)
                except Exception:
                    pass
            try:
                bare_model.id = None
                # Ownership references are set in memory by `attach_membership`; a rolled-back
                # attach leaves them populated on the retained models, so restore the snapshotted
                # (pre-store, standalone) references to keep the subtree retryable.
                if hasattr(bare_model, 'owner_id'):
                    bare_model.owner_id = state.get('owner_id')
            except Exception:
                pass
            node.base.attributes.reset(copy.deepcopy(state['attributes']))
            node.base.extras.reset(copy.deepcopy(state['extras']))
            try:
                node.backend_entity.repository_metadata = copy.deepcopy(state['repository_metadata'])
            except Exception:
                pass
            sandbox = get_config_option('storage.sandbox') or None
            repository = Repository(backend=SandboxRepositoryBackend(sandbox))
            for filepath, content in state['repository_content'].items():
                repository.put_object_from_filelike(io.BytesIO(content), str(filepath))
            node.base.repository._repository = repository
            node.label = state['label']
            node.description = state['description']

    @override
    def store(self) -> Self:
        """Claim and freeze the entire subtree atomically.

        On failure, including an enclosing transaction rollback, retained nodes remain
        unstored, editable and retryable.
        """
        if self.is_stored:
            return self
        if getattr(self, '_container_owner', None) is not None:
            msg = 'owned container children cannot be stored independently; store the ownership root instead'
            raise exceptions.ModificationNotAllowed(msg)
        self._validate_storability()
        self._validate()
        self._verify_are_parents_stored()

        subtree = self._collect_subtree()
        for node in subtree:
            if node is self:
                continue
            node._validate_storability()
            node._validate()
        specs = self._container_store_specs(subtree)
        from aiida.storage import ownership

        backend = self.backend
        if not isinstance(backend, ownership.WritableOwnershipBackend):
            msg = 'this storage backend does not support owned data containers'
            raise exceptions.InvalidOperation(msg)
        snapshot = self._snapshot_subtree(subtree)
        joined_outer = backend.in_transaction
        try:
            for node in subtree:
                node.base.repository._store()
            # Atomic relational freeze: node rows, owner references and membership rows
            # are validated and written in one storage transaction joining the enclosing
            # transaction when present. Only the ownership root carries
            # incoming provenance links.
            ownership.store_container_subtree(
                backend, [node.backend_entity for node in subtree], specs, self.base.links.incoming_cache
            )
        except Exception:
            self._recover_subtree(subtree, snapshot)
            raise

        for node in subtree:
            if isinstance(node, DataContainer):
                for _, child in node._iter_positioned():
                    if child.uuid in snapshot:
                        child._container_owner = node  # type: ignore[attr-defined]
        self.base.links.incoming_cache = []
        self.base.caching.rehash()
        if joined_outer:
            # Retain the snapshot for lazy recovery if the enclosing transaction rolls back.
            self._container_guard_armed = True
            self._container_recovery_snapshot = snapshot
        else:
            self._container_guard_armed = False
            self._container_recovery_snapshot = None

        if self.backend.autogroup.is_to_be_grouped(self):
            group = self.backend.autogroup.get_or_create_group()
            group.add_nodes(self)

        return self


@t.final
class DataList(DataContainer):
    """An ordered container that retains each member's node identity.

    On storage, the list owns unstored nodes and references stored standalone leaf
    nodes without adopting them. Slicing is not supported.
    """

    @property
    @override
    def _container_kind(self) -> t.Literal['list', 'dict']:
        """Return the membership kind of this container (``'list'``)."""
        return 'list'

    def __init__(self, value: t.Iterable[Node] | None = None, **kwargs: t.Any) -> None:
        """Initialize the node by appending each element of ``value``."""
        super().__init__(**kwargs)
        if value is not None:
            for element in value:
                self.append(element)

    def initialize(self) -> None:
        """Initialize the in-memory ordered membership."""
        super().initialize()
        self._container_entries: list[Node] = []

    def _materialize_child(self, key: str | None, child: Node) -> None:
        self._container_entries.append(child)

    def _iter_positioned(self) -> Iterator[tuple[None, Node]]:
        self._ensure_materialized()
        for child in self._container_entries:
            yield None, child

    def _hashable_members(self) -> list[str | None]:
        self._ensure_materialized()
        return [child.base.caching._compute_hash() for child in self._container_entries]

    def __len__(self) -> int:
        self._ensure_materialized()
        return len(self._container_entries)

    def __iter__(self) -> Iterator[Node]:
        self._ensure_materialized()
        return iter(list(self._container_entries))

    def _normalize_index(self, index: int) -> int:
        """Normalize ``index`` (including negative values) or raise ``IndexError``/``TypeError``."""
        if isinstance(index, bool) or not isinstance(index, int):
            msg = f'list indices must be integers, got {type(index).__name__}'
            raise TypeError(msg)
        self._ensure_materialized()
        normalized = index + len(self._container_entries) if index < 0 else index
        if normalized < 0 or normalized >= len(self._container_entries):
            raise IndexError('list index out of range')
        return normalized

    def __getitem__(self, index: int | slice) -> Node:
        if isinstance(index, slice):
            msg = 'slicing DataList is not supported'
            raise TypeError(msg)
        return self._container_entries[self._normalize_index(index)]

    def __setitem__(self, index: int | slice, source: Node) -> None:
        """Replace the element at ``index`` using the same insertion rules as :meth:`append`."""
        if isinstance(index, slice):
            msg = 'slicing DataList is not supported'
            raise TypeError(msg)
        self._require_mutable()
        position = self._normalize_index(index)
        self._container_entries[position] = self._validate_member(source)

    def __delitem__(self, index: int | slice) -> None:
        if isinstance(index, slice):
            msg = 'slicing DataList is not supported'
            raise TypeError(msg)
        self._require_mutable()
        position = self._normalize_index(index)
        del self._container_entries[position]

    def append(self, source: Node) -> None:
        """Append the supplied node without copying it.

        :param source: the data node or container to append.
        """
        self._require_mutable()
        self._container_entries.append(self._validate_member(source))

    def insert(self, index: int, source: Node) -> None:
        """Insert before ``index`` using the same insertion rules as :meth:`append`."""
        if isinstance(index, bool) or not isinstance(index, int):
            msg = f'list indices must be integers, got {type(index).__name__}'
            raise TypeError(msg)
        self._require_mutable()
        child = self._validate_member(source)
        size = len(self._container_entries)
        position = max(0, min(index + size if index < 0 else index, size))
        self._container_entries.insert(position, child)

    def pop(self, index: int = -1) -> Node:
        """Remove and return the draft member unchanged."""
        self._require_mutable()
        return self._container_entries.pop(self._normalize_index(index))

    def move(self, index: int, new_index: int) -> None:
        """Move the element at ``index`` to ``new_index``, shifting the elements in between."""
        self._require_mutable()
        old = self._normalize_index(index)
        child = self._container_entries.pop(old)
        size = len(self._container_entries)
        if isinstance(new_index, bool) or not isinstance(new_index, int):
            msg = f'list indices must be integers, got {type(new_index).__name__}'
            raise TypeError(msg)
        target = new_index + size + 1 if new_index < 0 else new_index
        target = max(0, min(target, size))
        self._container_entries.insert(target, child)

    def clear(self) -> None:
        """Remove all draft memberships."""
        self._require_mutable()
        self._container_entries.clear()


@t.final
class DataDict(DataContainer):
    """An insertion-ordered mapping from literal string keys to data nodes.

    On storage, the dictionary owns unstored nodes and references stored standalone
    leaf nodes without adopting them. Keys may contain at most 255 characters and
    no NULs. Replacing a value keeps its position; removing and reinserting a key
    moves it to the end.
    """

    @property
    @override
    def _container_kind(self) -> t.Literal['list', 'dict']:
        """Return the membership kind of this container (``'dict'``)."""
        return 'dict'

    def __init__(self, value: Mapping[str, Node] | t.Iterable[tuple[str, Node]] | None = None, **kwargs: t.Any) -> None:
        """Initialize with the supplied nodes as draft members."""
        super().__init__(**kwargs)
        if value is not None:
            items = value.items() if isinstance(value, Mapping) else value
            for key, element in items:
                self[key] = element

    def initialize(self) -> None:
        """Initialize the in-memory insertion-ordered membership."""
        super().initialize()
        self._container_entries: dict[str, Node] = {}

    @staticmethod
    def _check_key(key: object) -> str:
        """Require a string before SQLite's text affinity can coerce a non-string key."""
        if not isinstance(key, str):
            msg = f'dictionary keys must be strings, got {type(key).__name__}'
            raise TypeError(msg)
        return key

    def _materialize_child(self, key: str | None, child: Node) -> None:
        assert key is not None
        self._container_entries[key] = child

    def _iter_positioned(self) -> Iterator[tuple[str, Node]]:
        self._ensure_materialized()
        yield from self._container_entries.items()

    def _hashable_members(self) -> dict[str, str | None]:
        self._ensure_materialized()
        return {key: child.base.caching._compute_hash() for key, child in self._container_entries.items()}

    def __len__(self) -> int:
        self._ensure_materialized()
        return len(self._container_entries)

    def __iter__(self) -> Iterator[str]:
        self._ensure_materialized()
        return iter(list(self._container_entries.keys()))

    def __contains__(self, key: object) -> bool:
        self._check_key(key)
        self._ensure_materialized()
        return key in self._container_entries

    def __getitem__(self, key: str) -> Node:
        self._check_key(key)
        self._ensure_materialized()
        try:
            return self._container_entries[key]
        except KeyError:
            raise KeyError(key) from None

    def __setitem__(self, key: str, source: Node) -> None:
        """Map ``key`` to ``source`` without copying (replacement preserves position)."""
        self._check_key(key)
        self._require_mutable()
        self._container_entries[key] = self._validate_member(source)

    def __delitem__(self, key: str) -> None:
        self._check_key(key)
        self._require_mutable()
        try:
            del self._container_entries[key]
        except KeyError:
            raise KeyError(key) from None

    def pop(self, key: str) -> Node:
        """Remove ``key`` and return its draft member unchanged."""
        self._check_key(key)
        self._require_mutable()
        try:
            return self._container_entries.pop(key)
        except KeyError:
            raise KeyError(key) from None

    def clear(self) -> None:
        """Remove all draft memberships."""
        self._require_mutable()
        self._container_entries.clear()

    def get(self, key: str, default: t.Any | None = None) -> t.Any:  # type: ignore[override]
        """Return the owned child for ``key`` or ``default`` if the key is absent."""
        self._check_key(key)
        self._ensure_materialized()
        return self._container_entries.get(key, default)

    def keys(self) -> Iterator[str]:
        """Iterate over keys in persisted position order."""
        self._ensure_materialized()
        yield from list(self._container_entries.keys())

    def values(self) -> Iterator[Node]:
        """Iterate over owned values in persisted position order."""
        self._ensure_materialized()
        yield from list(self._container_entries.values())

    def items(self) -> Iterator[tuple[str, Node]]:
        """Iterate over ``(key, value)`` pairs in persisted position order."""
        self._ensure_materialized()
        yield from list(self._container_entries.items())
