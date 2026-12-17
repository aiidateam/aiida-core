.. _topics:data_containers:

***************
Data containers
***************

:py:class:`~aiida.orm.DataList` and :py:class:`~aiida.orm.DataDict` hold data *nodes*, whereas :py:class:`~aiida.orm.List` and :py:class:`~aiida.orm.Dict` hold plain values.
Each member is a node with its own UUID.
For example, after storing a ``DataList`` of structures, you can load an individual structure by its UUID or pass it directly to a calculation without passing the whole list.
The container itself is a node, so it can be stored, passed to processes, and linked like any other node.

Both classes are imported directly from :py:mod:`aiida.orm`:

.. code-block:: python

    from aiida.orm import DataDict, DataList, Int, Str

They are registered as ``core.data_list`` and ``core.data_dict`` in the ``aiida.data`` entry point group and can also be loaded with :py:func:`~aiida.plugins.factories.DataFactory`:

.. code-block:: python

    from aiida.plugins import DataFactory

    DataList = DataFactory('core.data_list')

Containers derive from :py:class:`~aiida.orm.DataContainer`, an abstract subclass of :py:class:`~aiida.orm.Data`.
Create containers with ``DataList`` or ``DataDict``; ``DataContainer`` cannot be instantiated directly.
Use ``Data`` for type checks, ports, and queries that accept both containers and other data nodes.
Querying ``DataContainer`` matches only ``DataList`` and ``DataDict``.

.. _topics:data_containers:editing:

Creating and editing containers
===============================

A ``DataList`` behaves like a mutable sequence of nodes, a ``DataDict`` like a mutable mapping from strings to nodes:

.. code-block:: ipython

    In [1]: fruits = DataList([Str('apple'), Str('pear')])

    In [2]: fruits.append(Str('kiwi'))

    In [3]: [node.value for node in fruits]
    Out[3]: ['apple', 'pear', 'kiwi']

    In [4]: mapping = DataDict({'a': Int(1), 'b': Int(2)})

    In [5]: mapping['a'].value
    Out[5]: 1

Lists support indexing (including negative indices), ``append``, ``insert``, ``pop``, ``move``, and ``clear``.
Dicts support lookup, assignment, ``del``, ``pop``, ``clear``, ``get``, ``keys``, ``values``, and ``items``.
``DataDict`` requires string keys and raises ``TypeError`` for non-string keys.
Keys are literal strings, not process port names, so ``sample-name`` and ``sample__name`` are both valid.
When storing a ``DataDict``, keys must be at most 255 characters long and cannot contain the NUL character (``'\x00'`` in Python).
Dicts keep insertion order: replacing a value keeps its position, while deleting a key and re-adding it moves the key to the end.
Slicing a ``DataList`` raises ``TypeError``; copy the elements you need into a new container instead.

.. _topics:data_containers:homogeneity:
.. _topics:data_containers:member_types:

Member types
============

Members may have different concrete types, including nested containers.
For example, a dictionary can contain a label, a scalar, and a nested list:

.. code-block:: python

    from aiida.orm import DataDict, DataList, Float, Int, Str

    result = DataDict({'label': Str('sample'), 'energy': Float(-1.2), 'counts': DataList([Int(2), Int(3)])})

An empty container can also be stored.
Clearing an unstored container puts no type constraints on its next insertion.

.. _topics:data_containers:copy:

Copies and references
=====================

Insertion retains the exact node supplied; it neither clones it nor claims ownership.
Removing a draft member returns the same node unchanged.
Process nodes and codes cannot be inserted, even as references.
Pass codes as separate process inputs instead.

Storing a container claims ownership of its unstored members.
If a node appears in more than one membership in the proposed tree or is already owned, ``store()`` raises ``IntegrityError`` without storing any part of the tree.
Use ``node.clone()`` explicitly when you want a separate node with the same content.

A ``DataList`` or ``DataDict`` can reference stored standalone leaf data on the same backend without taking ownership, preserving the UUID and provenance links of an existing calculation result.
A stored container or an already-owned node must be explicitly cloned before it can be stored as a member.
A node can be referenced by only one stored container at a time.
Use ``result.clone()`` to insert an independent owned copy instead.
Deleting the referencing container leaves the result intact; deleting the result while the container still references it is rejected.

.. _topics:data_containers:storing:

Storing a container
===================

When you call ``store()``, AiiDA saves the container and all its unstored members together, including members of nested containers.
If saving fails, none of those nodes are stored, and you can fix the problem and try again.
You can also store a member first, but the container will then treat it as an already-stored node and apply the rules for references described above.

.. code-block:: ipython

    In [1]: numbers = DataList([Int(1), Int(2)])

    In [2]: _ = numbers.store()

    In [3]: numbers.append(Int(3))
    ModificationNotAllowed: DataList with pk 1 is stored and its membership is immutable

Once stored, membership cannot change.
Owned members are already stored as part of the subtree and can be reloaded with :py:func:`~aiida.orm.load_node`:

.. code-block:: ipython

    In [4]: from aiida.orm import load_node

    In [5]: reloaded = load_node(numbers.pk)

    In [6]: [node.value for node in reloaded]
    Out[6]: [1, 2]

Reloading preserves each member's concrete type, as well as list order and dictionary insertion order.
Extras stay mutable after storage; everything else about the subtree is frozen.

.. _topics:data_containers:processes:

Using containers in processes
=============================

When a calculation takes a container as input, AiiDA records an ``INPUT_CALC`` link from the container and from each member, including members of nested containers and referenced nodes.
When a calculation creates a container as output, AiiDA records a ``CREATE`` link to the container and to every member it creates, including members of nested containers.
Workflows record ``INPUT_WORK`` when consuming a container and ``RETURN`` when returning one.
Tasks and graphs use ``INPUT`` instead of ``INPUT_CALC`` and ``INPUT_WORK``, respectively.
Workflow input and return links include nested and referenced members, and a ``RETURN`` link never changes a member's creator.
These additional links are visible through ``node.base.links`` but do not add ports to ``node.inputs`` or ``node.outputs``.

You can also pass a member directly as an input: the port links the member itself, without cloning it or linking its owner.
If the member is unstored, recording the calculation stores the member but not its draft container.

.. _topics:data_containers:querying:

Querying container contents
===========================

:py:class:`~aiida.orm.QueryBuilder` joins containers to their direct members with ``with_members``, and members back to their containing container with ``with_owner``:

.. code-block:: python

    from aiida.orm import DataList, Int, QueryBuilder, Str

    numbers = DataList([Int(2), Str('three')]).store()
    builder = (
        QueryBuilder()
        .append(DataList, filters={'id': numbers.pk}, tag='owner')
        .append(Int, with_members='owner', edge_filters={'position': 0}, project='id')
    )

Membership ``position`` (lists) and ``key`` (dicts) are available as edge filters.
The member class filters the join independently of the types of other members.
Each join matches one member; separate joins may match different members.
QueryBuilder does not follow these joins recursively; reaching nested members takes one join per level.

Following ownership in graph walks
==================================

:py:func:`~aiida.tools.graph.graph_traversers.traverse_graph` follows membership only when you pass ``LinkType.CONTAINS`` in ``links_forward`` or ``links_backward``.
Forward follows container to member, and backward follows member to owner.
For example, given a ``summary`` dict returned by a calculation, traverse from its ``'total'`` member to both its owner and its creator:

.. code-block:: python

    from aiida.common.links import LinkType
    from aiida.tools.graph.graph_traversers import traverse_graph

    walk = traverse_graph(
        [summary['total'].pk],
        links_backward=(LinkType.CONTAINS, LinkType.CREATE),
        get_links=True,
    )

The result contains actual provenance links in ``links`` and ownership edges in ``memberships``.
A ``CONTAINS`` edge is stored as a membership row, not a provenance link.
The ``creator`` property reads a node's direct incoming ``CREATE`` link; membership alone does not establish creation.
This identifies the calculation that created a member, but it does not recover the source of an explicitly cloned node.
You can also pass ``LinkType.CONTAINS`` in the ``link_types`` argument of :py:class:`~aiida.tools.visualization.Graph` to draw membership edges separately.

.. _topics:data_containers:groups:

Group membership
================

Adding or removing nodes in a group acts only on the nodes you pass, without following membership edges.
Group membership does not change container ownership.

.. code-block:: python

    group.add_nodes(container)                 # Add only the container.
    group.add_nodes([container, *container])   # Add the container and its direct members.

Deletion
========

By default, deletion follows ownership downwards, in addition to the ordinary provenance traversal rules.
Membership alone does not select a member's container or other members of that container for deletion.
For calculation inputs and outputs, ordinary provenance rules can select calculations that consumed or created the member, and their outputs.
Use ``--no-contains-forward`` to stop following membership during deletion; members not selected by other rules survive as standalone nodes with the same UUIDs.
Nested containers retain their own members, and referenced nodes are not selected for deletion merely because their container is deleted.
Preview the deletion, which reports detachment and changes to surviving containers, before confirming:

.. code-block:: console

    $ verdi node delete --dry-run --no-contains-forward 123

Archives
========

Archive selection follows ``CONTAINS`` backward to include ancestor containers, in addition to ordinary provenance traversal.
Use ``--contains-forward`` (Python: ``contains_forward=True``) to also include members recursively.
The archive contains a membership edge only if both endpoints are exported.

.. code-block:: python

    from aiida.tools.archive import create_archive

    create_archive([container[0]], filename='member-and-ancestors.aiida')
    create_archive([container], filename='with-members.aiida', contains_forward=True)

Import merges explicit membership by UUID and never removes existing edges just because they are absent from the archive.
For example, an empty archived container can merge into a populated container without removing its members.
A later import can supply missing edges if they do not conflict with stored ownership, positions, keys, or provenance links.

.. _topics:data_containers:limitations:

Limitations
===========

For container inputs, both list order and dictionary insertion order affect the process cache key.
When a calculation reuses a cached result, it gets a fresh copy of each output container and its members.
- The container set is closed: ``DataList`` and ``DataDict`` cannot be subclassed and no custom container types are supported.
- Slicing a ``DataList`` raises ``TypeError``.
- Querying is limited to direct membership joins as described above; there is no recursive traversal and no container-specific aggregation.
