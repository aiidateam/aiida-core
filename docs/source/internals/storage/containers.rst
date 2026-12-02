.. _internal_architecture:storage:containers:

***************
Data containers
***************

``DataList`` and ``DataDict`` are :py:class:`~aiida.orm.Data` nodes that hold leaf data or nested containers of different types.
Third-party container types are not supported; backend dispatch, class loading, and queries use the two reserved node types defined in ``aiida.storage.ownership``.
Containers use the same backend node entity as other data, but must be stored as part of an atomic subtree write.
For usage and examples, see :ref:`topics:data_containers`.


Ownership, not links
=====================

Storage claims ownership of unstored members; a ``DataList`` or ``DataDict`` can reference a stored standalone leaf without owning it.
Storage records ownership in two tables:

* ``db_dbnode.owner_id`` points to the node's immediate owner, or is ``NULL`` for a standalone node.
* ``db_dbmembership`` records a container, its member, the member's position, and its dictionary key if applicable.

.. code-block:: text

    db_dbnode  (base table: id, owner_id, and every other node column)
    ┌────────┬──────────┬─────────┐
    │ id (PK)│ owner_id │ …       │
    ├────────┼──────────┤         │
    │ 1 list │ NULL     │         │
    │ 2 int  │ 1        │         │
    │ 3 int  │ 1        │         │
    └────────┴──────────┴─────────┘
                        owner_id ──▶ id (NULL = standalone)

         │
    db_dbmembership
    ┌──────────┬──────────┬──────────┬──────┐
    │ owner_id │ child_id │ position │ key  │  owner_id ──▶ db_dbnode.id
    ├──────────┼──────────┼──────────┼──────┤  child_id ──▶ db_dbnode.id
    │ 1        │ 2        │ 0        │ NULL │
    │ 1        │ 3        │ 1        │ NULL │
    └──────────┴──────────┴──────────┴──────┘

The node's ``node_type`` identifies a list or dict, even when the container is empty and has no membership rows.
Typed reads check ``node_type`` to reject cross-kind access.

Storage invariants
==================

* **Keep the edge and the owner reference in sync.**
  For an owned member, write the membership row and the member's ``owner_id`` in the same transaction.
  For a referenced member, write the edge but leave the member standalone.
  A member can appear in at most one membership row, even as a reference.
* **Keep containment acyclic.**
  Foreign keys check that the endpoints exist; the storage layer checks that the owner is a supported container, that the member is data or a nested container, and that the edge does not create a cycle.
  Uniqueness constraints catch concurrent claims on the same member, but the cycle check is not a concurrency guarantee.
  If a caller needs that guarantee, it must serialize conflicting writes.
* **Read members in stored position order.**
  List members have no key; dictionary keys are literal strings, not process port labels.
  Do not infer iteration order from row order or renumber surviving members after deletion.


Membership and ownership
========================

Inserting a node into a draft container retains its identity without claiming ownership.
At store time, the ORM rejects cycles, repeated identities in the proposed tree, and already-owned nodes before writing the subtree.
Use ``clone()`` explicitly to create an independent node or subtree.
There is no persistent record of which source a clone came from.

Passing a container to a process records the root as a port input and writes additional links from its descendants and references in the transaction that stores the process.
The link type is ``INPUT`` for tasks and graphs, ``INPUT_CALC`` for other calculations, and ``INPUT_WORK`` for other workflows.
Returning a stored container from a workflow writes ``RETURN`` links to its members in the same transaction as the root link.
The additional links use reserved labels and are not separate ports.
Passing an owned member directly as a process input links that member to the port without linking its owner or changing ownership.
Processes still reject owned members as direct outputs.


Storing a subtree
=================

After validation, the ORM writes repository files and passes backend entities, positions, and keys to ``aiida.storage.ownership.store_container_subtree``.
Within one transaction, the storage function writes owned member node rows before their container rows, then writes the membership rows.
Leaf rows go through ``BackendNode.store``; container rows go through ``BackendNode.store_container`` within the same transaction.
For a calculation output, the transaction also writes ``CREATE`` links to the root and each newly owned descendant.
Only the root appears as an output port.

If an enclosing transaction rolls back, a callback restores the retained Python objects to their unstored state, even if a caller inspects a member before the root.
Callbacks from successful savepoints move to the enclosing transaction; callbacks from failed savepoints run immediately after rollback.
Recovery does not restore pending incoming provenance links that were cleared after storage, so retrying the store without re-adding those links can lose them.
Repository writes are not rolled back; storage maintenance can reclaim unreferenced files.

The collection API permits edits only before storage.
Graph deletion and archive import can change stored membership.


Class hierarchy
===============

.. code-block:: text

    Data
    └── DataContainer
        ├── DataList
        └── DataDict


Deletion and group membership
=============================

Graph deletion follows ordinary provenance rules and, by default, also follows ownership downward to owned descendants.
It does not follow ownership upward, though provenance traversal can still select a member's container.
The backend rejects the deletion if the approved membership changes no longer match the database.
With ``--no-contains-forward``, surviving owned members of deleted containers become standalone nodes.
Deleting a member removes its membership row without renumbering survivors and invalidates the hashes of the surviving container and its ancestors.
Low-level ``nodes.delete(pk)`` does not construct a graph deletion plan.

Group add and remove operations affect only the supplied nodes.


Queries and archives
====================

QueryBuilder joins immediate members with ``with_members`` and immediate containers with ``with_owner``.
Both joins expose ``position`` and ``key`` for edge filters and projections.
``with_incoming`` and ``with_outgoing`` include immediate membership as well as provenance links.
On PostgreSQL, equality lookups by membership ``child_id`` can use a hash index; the unique B-tree enforces one membership per member, including references.

Archive export follows membership upward to include ancestor containers.
Set ``contains_forward=True`` (CLI ``--contains-forward``) to also follow membership downward.
The archive stores membership edges only when both endpoints are included and does not change the source rows.
Import translates archive-local IDs and merges explicit edges in the same transaction as the nodes.
When reusing a UUID, import keeps existing edges that are absent from the archive and rejects conflicts.


Container caching
=================

Container hashes include each member's content hash, key, and whether it is owned or referenced, but not its UUID or owner ID.
Both list order and dictionary insertion order affect the hash.
A process with container inputs can be reused only if its current input hash still matches the recorded hash.
A container output can be reused only if its current hash matches the recorded hash.
Cache replay clones each output root once and recreates the descendants' ``CREATE`` links when storing the cloned subtree.


.. _internal_architecture:storage:containers:limitations:

Known limitations
=================

- QueryBuilder has no recursive membership traversal or container-specific aggregation.
  ``Data`` queries match containers and other data nodes, and ``DataContainer`` queries match only ``DataList`` and ``DataDict``.
- Slicing a ``DataList`` raises ``TypeError``.
