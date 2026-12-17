###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Enforce container ownership in the storage layer.

Membership records containment, not computational provenance. Owned members
are part of their container's lifecycle; referenced members remain independent.
The SQL backends share these rules so writes that bypass the ORM, such as archive
imports, enforce the same ownership invariants.

Cycle checks are best-effort under concurrent writes. Callers that need a strict
acyclicity guarantee must serialize conflicting writes.
"""

from __future__ import annotations

import typing as t
from collections.abc import Collection, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import or_
from sqlalchemy.orm import Session

from aiida.common import timezone
from aiida.common.exceptions import IntegrityError
from aiida.common.links import CONTAINER_MEMBER_LINK_PREFIX, INPUT_LINK_TYPES, LinkType
from aiida.orm.entities import EntityTypes
from aiida.orm.implementation.storage_backend import MembershipDeletion
from aiida.storage.utils import _create_smarter_in_clause

if t.TYPE_CHECKING:
    from aiida.orm.implementation import BackendNode
    from aiida.orm.implementation.storage_backend import RollbackCallback
    from aiida.orm.utils import LinkTriple

__all__ = (
    'CONTAINER_KINDS',
    'CONTAINER_NODE_TYPES',
    'DICT_NODE_TYPE',
    'LIST_NODE_TYPE',
    'OwnedContainerSpec',
    'OwnedMemberSpec',
    'OwnershipBackend',
    'OwnershipWriteModels',
    'assert_no_provenance_link_to_owned',
    'attach_membership',
    'container_kind_for',
    'default_bulk_node_rows',
    'expand_owned_members',
    'expand_ownership_closure',
    'get_membership_deletion',
    'invalidate_container_hashes',
    'is_container_node_type',
    'is_data_node_type',
    'is_ownable_node_type',
    'merge_membership',
    'prepare_membership_deletion',
    'store_container_input_links',
    'store_container_return_links',
    'store_container_subtree',
    'validate_bulk_node_insert',
    'validate_bulk_node_update',
    'validate_deletion_set',
    'validate_link_rows',
    'validate_membership_spec',
    'validate_ownership_graph',
    'validate_provenance_link_type',
)

#: Exact ``node_type`` identifiers eligible to own nodes. This is the single source of truth for the
#: supported container set, which is finite and closed: only ``DataList`` and ``DataDict`` (no
#: third-party containers). The shared container base stays internal and owns nothing. These must equal
#: ``DataList.class_node_type`` / ``DataDict.class_node_type`` (entry-point preserving underscore, e.g.
#: ``data.core.data_list.DataList.``); comparison is always exact string equality, never plugin
#: loading (storage must not import the ORM). Backend dispatch, class loading and QueryBuilder all
#: consult this mapping instead of duplicating the identifiers.
CONTAINER_NODE_TYPES: frozenset[str] = frozenset(
    {
        'data.core.data_list.DataList.',
        'data.core.data_dict.DataDict.',
    }
)

#: Exact ``node_type`` of the ordered container.
LIST_NODE_TYPE: str = 'data.core.data_list.DataList.'
#: Exact ``node_type`` of the keyed container.
DICT_NODE_TYPE: str = 'data.core.data_dict.DataDict.'
_TASK_NODE_TYPE = 'process.calculation.task.TaskNode.'
#: Mapping of container ``node_type`` to its membership kind (``'list'``/``'dict'``).
CONTAINER_KINDS: dict[str, str] = {LIST_NODE_TYPE: 'list', DICT_NODE_TYPE: 'dict'}

#: Membership kind: ``'list'`` (ordered, ``key IS NULL``) or ``'dict'`` (keyed, ``key IS NOT NULL``).
ContainerKind = t.Literal['list', 'dict']


def is_data_node_type(node_type: str | None) -> bool:
    """Recognize leaf data without loading plugins; use :func:`is_ownable_node_type` to include containers."""
    return isinstance(node_type, str) and node_type.startswith('data.') and node_type not in CONTAINER_NODE_TYPES


def is_ownable_node_type(node_type: str | None) -> bool:
    """Recognize eligible members by stored type, excluding built-in codes without loading plugins."""
    if isinstance(node_type, str) and node_type.startswith('data.core.code.'):
        return False
    return is_data_node_type(node_type) or is_container_node_type(node_type)


def is_container_node_type(node_type: str | None) -> bool:
    """Recognize supported containers without loading plugins."""
    return node_type in CONTAINER_NODE_TYPES


def container_kind_for(owner_node_type: str | None) -> ContainerKind | None:
    """Return the membership kind from the owner's stored type, or ``None`` for a non-container."""
    if owner_node_type is None:
        return None
    kind = CONTAINER_KINDS.get(owner_node_type)
    return t.cast('ContainerKind | None', kind)


def validate_membership_spec(
    *,
    owner_node_type: str | None,
    child_node_type: str | None,
    position: t.Any,
    key: t.Any,
) -> None:
    """Validate an individual input row before checking it against the stored graph.

    :raises IntegrityError: if the row's fields violate the membership rules.
    """
    if not is_container_node_type(owner_node_type):
        msg = f'Ineligible owner node type: {owner_node_type!r}. Only containers may own nodes.'
        raise IntegrityError(msg)
    if not is_ownable_node_type(child_node_type):
        msg = f'Ineligible member node type: {child_node_type!r}. Only non-code data nodes may be container members.'
        raise IntegrityError(msg)
    if not isinstance(position, int) or isinstance(position, bool) or position < 0:
        msg = f'Invalid membership position: {position!r}. Position must be an integer >= 0.'
        raise IntegrityError(msg)
    # SQLite can coerce non-string values to text. Reject them before that loses the original key type.
    if key is not None and not isinstance(key, str):
        msg = f'Invalid membership key: {key!r}. Dictionary keys must be strings, never coerced.'
        raise IntegrityError(msg)


def _node_rows_by_id(session, node_model, ids: set[int]) -> dict[int, t.Any]:
    """Return ``{id: row}`` for stored node rows (``id``, ``node_type``, ``owner_id``)."""
    if not ids:
        return {}
    rows = session.query(node_model).filter(node_model.id.in_(sorted(ids))).all()
    return {row.id: row for row in rows}


def validate_ownership_graph(
    session,
    node_model,
    membership_model,
    *,
    owner_id: int,
    owner_node_type: str | None,
    members: list[dict],
    kind: ContainerKind | None = None,
    allow_existing_members: bool = False,
) -> None:
    """Validate a container's proposed membership against the live database before writing.

    A member marked ``reference=True`` remains standalone. Existing membership
    is not replaced; a conflicting insertion is rejected as a whole.

    :param session: active SQLAlchemy session; the caller owns the transaction.
    :param node_model: backend node model.
    :param membership_model: backend membership model.
    :param owner_id: stored container ID.
    :param owner_node_type: stored container type.
    :param members: proposed membership records.
    :param kind: expected kind, inferred from the owner's stored type if omitted.
    :raises IntegrityError: if the proposed graph violates ownership rules.
    """
    if not is_container_node_type(owner_node_type):
        msg = f'Ineligible owner node type: {owner_node_type!r}. Only containers may own nodes.'
        raise IntegrityError(msg)
    resolved_kind = kind if kind is not None else container_kind_for(owner_node_type)
    if resolved_kind not in ('list', 'dict'):
        msg = f'Unknown container kind for owner node type {owner_node_type!r} (kind={kind!r}).'
        raise IntegrityError(msg)
    if (
        kind is not None
        and container_kind_for(owner_node_type) is not None
        and kind != container_kind_for(owner_node_type)
    ):
        msg = (
            f'Container-kind mismatch: owner node type {owner_node_type!r} is a '
            f'{container_kind_for(owner_node_type)} container but accessed as {kind}.'
        )
        raise IntegrityError(msg)

    seen_positions: set[int] = set()
    seen_keys: set[str] = set()
    member_ids: list[int] = []
    for spec in members:
        try:
            member_id = spec['child_id']
            member_node_type = spec['child_node_type']
            position = spec['position']
            key = spec.get('key')
        except KeyError as exc:
            msg = f'Membership spec missing field: {exc}.'
            raise IntegrityError(msg) from exc
        if member_id == owner_id:
            msg = f'Ownership cycle: node {owner_id} cannot own itself.'
            raise IntegrityError(msg)
        validate_membership_spec(
            owner_node_type=owner_node_type,
            child_node_type=member_node_type,
            position=position,
            key=key,
        )
        # List-vs-dict key discipline: list members carry key NULL (position is the
        # semantic order); dict members carry a NOT NULL string key (position is insertion order,
        # ORDER BY-only, never a lookup).
        if resolved_kind == 'list' and key is not None:
            msg = (
                f'Container-kind violation: list container {owner_id} member at position {position} '
                f'carries key {key!r}; list entries must have key NULL.'
            )
            raise IntegrityError(msg)
        if resolved_kind == 'dict' and key is None:
            msg = (
                f'Container-kind violation: dict container {owner_id} member at position {position} '
                'has no key; dict entries must have a NOT NULL string key.'
            )
            raise IntegrityError(msg)
        if position in seen_positions:
            msg = f'Duplicate membership position {position} for owner {owner_id}.'
            raise IntegrityError(msg)
        seen_positions.add(position)
        if key is not None:
            if key in seen_keys:
                msg = f'Duplicate membership key {key!r} for owner {owner_id}.'
                raise IntegrityError(msg)
            seen_keys.add(key)
        if spec.get('reference', False) and not is_data_node_type(member_node_type):
            msg = f'Reference target {member_id} must be a standalone data node, not a container.'
            raise IntegrityError(msg)
        member_ids.append(member_id)

    if len(set(member_ids)) != len(member_ids):
        msg = f'Exclusive ownership violation: duplicate member in membership insert for owner {owner_id}.'
        raise IntegrityError(msg)

    # Cross-check live database state: members must exist, be data nodes
    # matching the spec types, and currently be standalone (owner_id NULL)
    # with no pre-existing membership row.
    rows = _node_rows_by_id(session, node_model, set(member_ids) | {owner_id})
    if owner_id not in rows:
        msg = f'Owner node {owner_id} does not exist.'
        raise IntegrityError(msg)
    for spec in members:
        member_id = spec['child_id']
        row = rows.get(member_id)
        if row is None:
            msg = f'Member node {member_id} does not exist.'
            raise IntegrityError(msg)
        if getattr(row, 'node_type') != spec['child_node_type']:
            msg = (
                f'Member node {member_id} type {getattr(row, "node_type")!r} disagrees with '
                f'spec type {spec["child_node_type"]!r}.'
            )
            raise IntegrityError(msg)
        if getattr(row, 'owner_id') is not None:
            msg = (
                f'Exclusive ownership violation: member {member_id} is already owned '
                f'by node {getattr(row, "owner_id")}. Ownership cannot be transferred in place.'
            )
            raise IntegrityError(msg)
        existing = session.query(membership_model).filter(membership_model.child_id == member_id).one_or_none()
        if existing is not None:
            msg = (
                f'Agreement violation: member {member_id} already has a membership row '
                f'from owner {existing.owner_id}. One membership row per owned member.'
            )
            raise IntegrityError(msg)

    # Only archive merging can extend a stored container, after checking for conflicts.
    if members and not allow_existing_members:
        clashes = session.query(membership_model).filter(membership_model.owner_id == owner_id).all()
        if clashes:
            msg = (
                f'Stored membership is immutable: owner {owner_id} already has '
                f'{len(clashes)} stored membership row(s); cannot add more in place.'
            )
            raise IntegrityError(msg)

    # Acyclicity: walk stored ownership edges upward from the owner; no
    # candidate member may be an ancestor of the owner.
    ancestors: set[int] = set()
    cursor: int | None = owner_id
    while cursor is not None:
        cursor_row = rows.get(cursor)
        if cursor_row is None:
            cursor_row = session.query(node_model).filter(node_model.id == cursor).one_or_none()
            if cursor_row is None:
                break
        parent = getattr(cursor_row, 'owner_id')
        if parent is None:
            break
        if parent in ancestors:
            msg = f'Ownership cycle detected above node {owner_id}.'
            raise IntegrityError(msg)
        ancestors.add(parent)
        if parent in member_ids:
            msg = f'Ownership cycle: member {parent} is an ancestor of owner {owner_id}.'
            raise IntegrityError(msg)
        cursor = parent


def expand_ownership_closure(
    session: Session, node_model: t.Any, membership_model: t.Any, pks: t.Iterable[int]
) -> set[int]:
    """Return the ownership roots of the given nodes and all their owned descendants.

    References do not join ownership units.
    """
    targets = set(pks)
    # Fetch each frontier in bulk; a wide ownership unit should not require a query per node.
    parents: dict[int, int | None] = {}
    frontier = targets
    while frontier:
        owners = dict(
            session.query(node_model.id, node_model.owner_id)
            .filter(_create_smarter_in_clause(session, node_model.id, list(frontier)))
            .tuples()
        )
        parents.update((pk, owners.get(pk)) for pk in frontier)
        frontier = {owner for owner in owners.values() if owner is not None and owner not in parents}

    roots: set[int] = set()
    for pk in targets:
        cursor = pk
        seen: set[int] = set()
        while cursor not in seen:
            seen.add(cursor)
            parent = parents[cursor]
            if parent is None:
                break
            cursor = parent
        roots.add(cursor)

    return _expand_owned_members(session, node_model, membership_model, roots)


def _expand_owned_members(session: Session, node_model: t.Any, membership_model: t.Any, targets: set[int]) -> set[int]:
    expanded = targets.copy()
    frontier = targets
    while frontier:
        members = (
            session.query(membership_model.child_id)
            .join(node_model, node_model.id == membership_model.child_id)
            .filter(
                _create_smarter_in_clause(session, membership_model.owner_id, list(frontier)),
                node_model.owner_id == membership_model.owner_id,
            )
        )
        frontier = {member_id for (member_id,) in members} - expanded
        expanded.update(frontier)
    return expanded


def expand_owned_members(backend: t.Any, pks: t.Iterable[int]) -> set[int]:
    """Include owned descendants without following links to references or parents."""
    targets = set(pks)
    get_models = getattr(backend, '_ownership_models', None)
    if not targets or get_models is None:
        return targets
    node_model, membership_model = get_models()
    return _expand_owned_members(backend.get_session(), node_model, membership_model, targets)


def get_membership_deletion(
    session: Session, node_model: t.Any, membership_model: t.Any, ids: list[int]
) -> MembershipDeletion:
    """Determine which surviving nodes are detached and which containers lose members."""
    if not ids:
        return MembershipDeletion()
    deleting_owner = _create_smarter_in_clause(session, membership_model.owner_id, ids)
    deleting_member = _create_smarter_in_clause(session, membership_model.child_id, ids)
    edited = session.query(membership_model.owner_id).filter(deleting_member, ~deleting_owner).distinct()
    detached = (
        session.query(membership_model.child_id)
        .join(node_model, node_model.id == membership_model.child_id)
        .filter(deleting_owner, ~deleting_member, node_model.owner_id == membership_model.owner_id)
    )
    return MembershipDeletion(
        detached=frozenset(member for (member,) in detached),
        edited_containers=frozenset(owner for (owner,) in edited),
    )


def invalidate_container_hashes(session: Session, node_model: t.Any, ids: t.Iterable[int]) -> None:
    """Invalidate changed containers and their ancestors in the same transaction."""
    seen: set[int] = set()
    frontier = set(ids)
    now = timezone.now()
    while frontier:
        seen.update(frontier)
        rows = session.query(node_model).filter(_create_smarter_in_clause(session, node_model.id, list(frontier)))
        frontier = set()
        for row in rows:
            if '_aiida_hash' in row.extras:
                row.extras = {key: value for key, value in row.extras.items() if key != '_aiida_hash'}
            row.mtime = now
            if row.owner_id is not None and row.owner_id not in seen:
                frontier.add(row.owner_id)


def validate_deletion_set(session, node_model, membership_model, pks: t.Iterable[int]) -> None:
    """Require explicit approval of the full ownership units, without relying on cascades.

    :raises IntegrityError: if the set omits part of an ownership unit or leaves a surviving reference.
    """
    targets = set(pks)
    if not targets:
        return
    expanded = expand_ownership_closure(session, node_model, membership_model, targets)
    if not expanded.issubset(targets):
        missing = sorted(expanded - targets)
        msg = (
            'Deletion set is not ownership-closed: ownership expansion requires '
            f'nodes {missing}. Expand the request to the full ownership unit(s) '
            'and revalidate with explicit approval; database cascades alone are not sufficient.'
        )
        raise IntegrityError(msg)
    ids = list(targets)
    edge = (
        session.query(membership_model)
        .filter(
            _create_smarter_in_clause(session, membership_model.child_id, ids),
            ~_create_smarter_in_clause(session, membership_model.owner_id, ids),
        )
        .first()
    )
    if edge is not None:
        msg = f'Cannot delete node {edge.child_id}: container {edge.owner_id} still references it.'
        raise IntegrityError(msg)


def prepare_membership_deletion(
    session: Session,
    node_model: t.Any,
    membership_model: t.Any,
    pks: list[int],
    *,
    plan: MembershipDeletion | None,
) -> None:
    """Validate the deletion plan and remove membership before deleting nodes.

    :param session: active session in the deletion transaction.
    :param node_model: mapped class for nodes.
    :param membership_model: mapped class for membership edges.
    :param pks: IDs of the nodes to delete.
    :param plan: approved changes to surviving nodes, or ``None`` to require ownership closure.
    :raises IntegrityError: if deletion is not ownership-closed or the approved plan has changed.
    """
    if plan is None:
        validate_deletion_set(session, node_model, membership_model, pks)
    else:
        if get_membership_deletion(session, node_model, membership_model, pks) != plan:
            msg = 'Container membership changed since deletion was planned; rerun the deletion.'
            raise IntegrityError(msg)
        if plan.detached:
            session.query(node_model).filter(
                _create_smarter_in_clause(session, node_model.id, sorted(plan.detached))
            ).update({node_model.owner_id: None}, synchronize_session='fetch')
        invalidate_container_hashes(session, node_model, plan.edited_containers)
    session.query(membership_model).filter(
        or_(
            _create_smarter_in_clause(session, membership_model.owner_id, pks),
            _create_smarter_in_clause(session, membership_model.child_id, pks),
        )
    ).delete(synchronize_session='fetch')


def default_bulk_node_rows(rows: list[dict]) -> None:
    """Default older archive rows to standalone in place before the backend checks their keys."""
    for row in rows:
        row.setdefault('owner_id', None)


def validate_bulk_node_insert(rows: list[dict]) -> None:
    """Require owned nodes to be written with their membership via :func:`attach_membership`.

    :raises IntegrityError: if a bulk row already has an owner.
    """
    for row in rows:
        if row.get('owner_id') is not None:
            msg = (
                'Cannot bulk-insert an owned node: owner references must be created atomically '
                'with membership rows via `attach_membership`.'
            )
            raise IntegrityError(msg)


def validate_bulk_node_update(rows: list[dict]) -> None:
    """Protect stored ownership from bulk updates; the database has no immutability trigger.

    :raises IntegrityError: if an update touches ``owner_id``.
    """
    for row in rows:
        if 'owner_id' in row:
            msg = 'Cannot update stored ownership: `owner_id` is immutable once stored.'
            raise IntegrityError(msg)


def validate_provenance_link_type(value: object) -> None:
    """Reject ``CONTAINS`` when writing to the provenance link table.

    :param value: the link type enum or its stored value.
    :raises IntegrityError: if the type is ``CONTAINS``.
    """
    if value in (LinkType.CONTAINS, LinkType.CONTAINS.value):
        msg = 'Rejected non-provenance CONTAINS link: use membership storage instead.'
        raise IntegrityError(msg)


def validate_link_rows(session, node_model, rows: list[dict]) -> None:
    """Reject non-provenance links and disallowed links involving owned nodes.

    Input links may originate at an owned member. Member creation and return links
    may target one, as may a named task return.

    :raises IntegrityError: on any violation.
    """
    endpoints: set[int] = set()
    return_sources: dict[int, set[int]] = {}
    input_types = {kind.value for kind in INPUT_LINK_TYPES}
    for row in rows:
        link_type = row.get('type')
        validate_provenance_link_type(link_type)
        member_link = row.get('label', '').startswith(CONTAINER_MEMBER_LINK_PREFIX)
        if link_type not in input_types:
            endpoints.add(row['input_id'])
        if member_link and link_type in (LinkType.CREATE.value, LinkType.RETURN.value):
            continue
        if link_type == LinkType.RETURN.value:
            return_sources.setdefault(row['output_id'], set()).add(row['input_id'])
        else:
            endpoints.add(row['output_id'])
    for endpoint_id in endpoints:
        assert_no_provenance_link_to_owned(session, node_model, endpoint_id=endpoint_id)
    for endpoint_id, sources in return_sources.items():
        assert_no_provenance_link_to_owned(session, node_model, endpoint_id=endpoint_id, task_return_sources=sources)


class OwnershipWriteModels(t.NamedTuple):
    """Mapped classes for the writable backend's ownership and provenance tables."""

    # SQLite builds these mapped classes dynamically; their columns aren't statically typed.
    node: t.Any
    membership: t.Any
    link: t.Any


@t.runtime_checkable
class OwnershipBackend(t.Protocol):
    """SQLAlchemy backend capability required by ownership writes."""

    def get_ownership_write_models(self) -> OwnershipWriteModels:
        """Return the mapped classes bound to this backend's session."""

    def get_session(self) -> Session:
        """Return the active session."""

    @property
    def in_transaction(self) -> bool:
        """Whether an explicit backend transaction is active."""

    def transaction(self) -> AbstractContextManager[Session]:
        """Open a backend transaction, using a savepoint if nested."""

    def add_rollback_callback(self, callback: RollbackCallback) -> None:
        """Run the callback if the active transaction or an enclosing transaction rolls back."""

    def bulk_insert(self, entity_type: EntityTypes, rows: list[dict], allow_defaults: bool = False) -> list[int]:
        """Insert rows through the backend's bulk-write guards."""


def attach_membership(
    backend: OwnershipBackend, owner_id: int, members: list[dict], *, kind: ContainerKind | None = None
) -> None:
    """Write membership edges and their owner references in one transaction.

    Join an enclosing transaction if present.

    :param backend: SQL storage backend that supports ownership writes.
    :param owner_id: stored container ID.
    :param members: proposed membership records; ``reference=True`` leaves a member standalone.
    :param kind: expected kind, inferred from the owner's stored type if omitted.
    :raises IntegrityError: if the proposed membership violates ownership rules.
    """
    _write_membership(backend, owner_id, members, kind=kind, merge=False)


def merge_membership(backend: OwnershipBackend, owner_id: int, members: list[dict], *, kind: ContainerKind) -> None:
    """Add missing archived edges without changing existing membership.

    :param backend: SQL storage backend that supports ownership writes.
    :param owner_id: stored container ID.
    :param members: archived membership records.
    :param kind: expected kind of the owner.
    :raises IntegrityError: if the edges conflict with stored membership or provenance.
    """
    _write_membership(backend, owner_id, members, kind=kind, merge=True)


def _write_membership(
    backend: OwnershipBackend,
    owner_id: int,
    members: list[dict],
    *,
    kind: ContainerKind | None,
    merge: bool,
) -> None:
    node_model, membership_model, link_model = backend.get_ownership_write_models()
    session = backend.get_session()
    with nullcontext() if backend.in_transaction else backend.transaction():
        owner = session.query(node_model).filter(node_model.id == owner_id).one_or_none()
        if owner is None:
            msg = f'Owner node {owner_id} does not exist.'
            raise IntegrityError(msg)
        if not is_container_node_type(owner.node_type):
            msg = f'Ineligible owner node type: {owner.node_type!r}. Only containers may own nodes.'
            raise IntegrityError(msg)
        if kind is not None:
            resolved_kind = kind
        else:
            inferred = container_kind_for(owner.node_type)
            if inferred is None:
                msg = f'Unknown container kind for owner {owner_id} (node_type={owner.node_type!r}).'
                raise IntegrityError(msg)
            resolved_kind = inferred
        if merge:
            members = _members_to_merge(session, node_model, membership_model, link_model, owner, members)
            if not members:
                return
        validate_ownership_graph(
            session,
            node_model,
            membership_model,
            owner_id=owner_id,
            owner_node_type=owner.node_type,
            members=members,
            kind=resolved_kind,
            allow_existing_members=merge,
        )
        sqlite = session.get_bind().dialect.name == 'sqlite'
        for spec in members:
            key = spec.get('key')
            # SQLite ignores the VARCHAR length and accepts embedded NULs. PostgreSQL already rejects both.
            if sqlite and key is not None:
                if len(key) > 255:
                    msg = 'Membership keys cannot exceed 255 characters.'
                    raise IntegrityError(msg)
                if '\x00' in key:
                    msg = 'Membership keys cannot contain NUL characters.'
                    raise IntegrityError(msg)
            if not spec.get('reference', False):
                member = session.query(node_model).filter(node_model.id == spec['child_id']).one()
                member.owner_id = owner_id
            session.add(
                membership_model(
                    owner_id=owner_id,
                    child_id=spec['child_id'],
                    position=spec['position'],
                    key=key,
                )
            )
        if merge:
            invalidate_container_hashes(session, node_model, [owner_id])
        session.flush()


def _member_link_label(owner_uuid: str | UUID, member_uuid: str | UUID) -> str:
    """Use UUIDs to preserve the link label when an archive remaps database IDs."""
    return f'{CONTAINER_MEMBER_LINK_PREFIX}{owner_uuid}_{member_uuid}'.replace('-', '')


def _members_to_merge(session, node_model, membership_model, link_model, owner, members: list[dict]) -> list[dict]:
    """Reuse matching edges and reject changes to existing membership or adoption of unrelated linked nodes."""
    from sqlalchemy import or_

    owner_id = owner.id
    rows = (
        session.query(membership_model, node_model.owner_id, node_model.node_type)
        .join(node_model, node_model.id == membership_model.child_id)
        .filter(membership_model.owner_id == owner_id)
    )
    by_member = {edge.child_id: (edge, parent, node_type) for edge, parent, node_type in rows}
    occupied_positions = {edge.position for edge, _, _ in by_member.values()}
    occupied_keys = {edge.key for edge, _, _ in by_member.values() if edge.key is not None}
    pending = []
    for spec in members:
        member_id = spec['child_id']
        if member_id in by_member:
            edge, parent, node_type = by_member[member_id]
            expected_parent = None if spec.get('reference', False) else owner_id
            if (edge.position, edge.key, parent, node_type) != (
                spec['position'],
                spec['key'],
                expected_parent,
                spec['child_node_type'],
            ):
                msg = f'Container {owner_id} already has a different membership edge for node {member_id}.'
                raise IntegrityError(msg)
            continue
        if spec['position'] in occupied_positions or spec['key'] in occupied_keys:
            msg = f'Container {owner_id} already has a member at position {spec["position"]} or key {spec["key"]!r}.'
            raise IntegrityError(msg)
        pending.append(spec)

    owned = {spec['child_id'] for spec in pending if not spec.get('reference', False)}
    if owned:
        owned_ids = tuple(owned)
        member_uuids = dict(
            session.query(node_model.id, node_model.uuid)
            .filter(_create_smarter_in_clause(session, node_model.id, owned_ids))
            .all()
        )
        links = session.query(link_model.input_id, link_model.output_id, link_model.type, link_model.label).filter(
            or_(
                _create_smarter_in_clause(session, link_model.input_id, owned_ids),
                _create_smarter_in_clause(session, link_model.output_id, owned_ids),
            )
        )
        input_types = {kind.value for kind in INPUT_LINK_TYPES}
        for source_id, target_id, link_type, label in links:
            # A partial archive may keep a member's provenance without its owner.
            member_id = None
            if link_type in (LinkType.CREATE.value, LinkType.RETURN.value) and source_id not in owned:
                member_id = target_id
            elif link_type in input_types and target_id not in owned:
                member_id = source_id
            member_uuid = member_uuids.get(member_id)
            if member_uuid is not None:
                if label == _member_link_label(owner.uuid, member_uuid):
                    continue
                if link_type == LinkType.RETURN.value and _is_task_node(session, node_model, source_id):
                    continue
            msg = 'Cannot adopt a node with existing provenance links as a container member.'
            raise IntegrityError(msg)
    return pending


@dataclass
class OwnedMemberSpec:
    """Describe a member before storage has assigned its database ID."""

    entity: BackendNode
    position: int
    key: str | None = None
    reference: bool = False


@dataclass
class OwnedContainerSpec:
    """Describe a container using backend entities, with members in iteration order."""

    owner: BackendNode
    members: list[OwnedMemberSpec] = field(default_factory=list)
    kind: ContainerKind | None = None


def store_container_subtree(
    backend: OwnershipBackend,
    entities: Sequence[BackendNode],
    containers: Sequence[OwnedContainerSpec],
    root_links: Sequence[LinkTriple] | None = None,
    *,
    clean: bool = True,
) -> None:
    """Persist a subtree in one transaction without involving the ORM.

    The caller prepares repository content and recovers in-memory state on failure.
    If a calculation creates the root, it also creates every newly stored descendant.

    :param backend: SQL storage backend.
    :param entities: nonempty sequence of backend entities in post-order (root last).
    :param containers: membership specs, nested containers first.
    :param root_links: incoming links for the root, including its creator if applicable.
    :param clean: whether to clean attributes and extras before storing.
    """
    if not entities:
        msg = 'Cannot store an empty container subtree: at least the ownership root is required.'
        raise IntegrityError(msg)
    root = entities[-1]
    creator = next((link.node for link in root_links or () if link.link_type is LinkType.CREATE), None)
    with backend.transaction():
        for entity in entities:
            links = root_links if entity is root else None
            if is_container_node_type(entity.node_type):
                entity.store_container(links, clean=clean)
            else:
                entity.store(links, clean=clean)
        for spec in containers:
            members = [
                {
                    'child_id': member.entity.pk,
                    'child_node_type': member.entity.node_type,
                    'position': member.position,
                    'key': member.key,
                    'reference': member.reference,
                }
                for member in spec.members
            ]
            owner_id = spec.owner.pk
            if owner_id is None:
                msg = f'Membership owner {spec.owner.uuid} was not stored.'
                raise IntegrityError(msg)
            attach_membership(backend, owner_id, members, kind=spec.kind)

        if creator is not None and len(entities) > 1:
            backend.bulk_insert(
                EntityTypes.LINK,
                [
                    {
                        'input_id': creator.pk,
                        'output_id': member.entity.pk,
                        'type': LinkType.CREATE.value,
                        'label': _member_link_label(spec.owner.uuid, member.entity.uuid),
                    }
                    for spec in containers
                    for member in spec.members
                    if not member.reference
                ],
            )


def store_container_input_links(
    backend: OwnershipBackend,
    *,
    process_id: int,
    container_ids: set[int],
    direct_input_ids: set[int],
    link_type: LinkType,
) -> None:
    """Record member dependencies in the transaction that stores the process inputs."""
    _store_container_member_links(
        backend, process_id=process_id, container_ids=container_ids, linked_ids=direct_input_ids, link_type=link_type
    )


def store_container_return_links(backend: OwnershipBackend, *, workflow_id: int, container_id: int) -> None:
    """Record member returns in the transaction that links the container to the workflow."""
    # Port links do not replace member links: outputs can be emitted in separate steps.
    models = backend.get_ownership_write_models()
    linked_ids = {
        node_id
        for (node_id,) in backend.get_session()
        .query(models.link.output_id)
        .filter_by(input_id=workflow_id, type=LinkType.RETURN.value)
        .filter(models.link.label.startswith(CONTAINER_MEMBER_LINK_PREFIX, autoescape=True))
    }
    _store_container_member_links(
        backend,
        process_id=workflow_id,
        container_ids={container_id},
        linked_ids=linked_ids,
        link_type=LinkType.RETURN,
    )


def _store_container_member_links(
    backend: OwnershipBackend,
    *,
    process_id: int,
    container_ids: set[int],
    linked_ids: set[int],
    link_type: LinkType,
) -> None:
    """Walk nested membership, including references, without duplicating existing links."""
    from sqlalchemy.orm import aliased

    session = backend.get_session()
    node_model, membership_model, _ = backend.get_ownership_write_models()
    owner = aliased(node_model)
    frontier = container_ids
    expanded = set(container_ids)
    seen = set(linked_ids)
    rows = []

    while frontier:
        members = (
            session.query(owner.uuid, node_model.id, node_model.uuid, node_model.node_type)
            .select_from(membership_model)
            .join(owner, owner.id == membership_model.owner_id)
            .join(node_model, node_model.id == membership_model.child_id)
            .filter(_create_smarter_in_clause(session, membership_model.owner_id, tuple(frontier)))
        )
        frontier = set()
        for owner_uuid, member_id, member_uuid, member_type in members:
            if member_id not in expanded and is_container_node_type(member_type):
                expanded.add(member_id)
                frontier.add(member_id)
            if member_id in seen:
                continue
            seen.add(member_id)
            source, target = (process_id, member_id) if link_type is LinkType.RETURN else (member_id, process_id)
            rows.append(
                {
                    'input_id': source,
                    'output_id': target,
                    'type': link_type.value,
                    'label': _member_link_label(owner_uuid, member_uuid),
                }
            )

    if rows:
        backend.bulk_insert(EntityTypes.LINK, rows)


def _is_task_node(session: Session, node_model: t.Any, node_id: int) -> bool:
    """Identify a task without loading its ORM class."""
    return session.query(node_model.node_type).filter(node_model.id == node_id).scalar() == _TASK_NODE_TYPE


def assert_no_provenance_link_to_owned(
    session,
    node_model,
    *,
    endpoint_id: int,
    role: str = 'endpoint',
    task_return_sources: Collection[int] = (),
) -> None:
    """Reject an owned node at a link endpoint where ownership is not allowed.

    :param session: the active SQLAlchemy session.
    :param endpoint_id: pk of the link endpoint to check.
    :param role: label used in the error message (``'source'``/``'target'``).
    :param task_return_sources: source IDs of RETURN links targeting the endpoint, to be checked for task type.
    :raises IntegrityError: if the endpoint is owned and the link is not allowed.
    """
    row = session.query(node_model).filter(node_model.id == endpoint_id).one_or_none()
    if row is None or row.owner_id is None:
        return
    if task_return_sources and all(_is_task_node(session, node_model, source) for source in task_return_sources):
        return
    msg = (
        f'Rejected provenance link to owned {role} node {endpoint_id} '
        f'(owned by {row.owner_id}). Use container member provenance links instead.'
    )
    raise IntegrityError(msg)
