###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""The QueryBuilder: A class that allows you to query the AiiDA database, independent from backend.
Note that the backend implementation is enforced and handled with a composition model!
:func:`QueryBuilder` is the frontend class that the user can use. It inherits from *object* and contains
backend-specific functionality. Backend specific functionality is provided by the implementation classes.

These inherit from :func:`aiida.orm.implementation.querybuilder.BackendQueryBuilder`,
an interface classes which enforces the implementation of its defined methods.
An instance of one of the implementation classes becomes a member of the :func:`QueryBuilder` instance
when instantiated by the user.
"""

from __future__ import annotations

import typing as t
import warnings
from collections.abc import Iterable, Sequence
from copy import deepcopy
from inspect import isclass as inspect_isclass

from aiida.common.log import AIIDA_LOGGER
from aiida.common.warnings import warn_deprecation
from aiida.manage import get_manager
from aiida.orm import convert, entities, qb_fields
from aiida.orm.entities import EntityTypes
from aiida.orm.implementation.querybuilder import (
    GROUP_ENTITY_TYPE_PREFIX,
    BackendQueryBuilder,
    EntityRelationships,
    PathItemType,
    QueryDictType,
)

if t.TYPE_CHECKING:
    from aiida.engine import Process
    from aiida.orm.implementation import StorageBackend

__all__ = ('QueryBuilder',)

# re-usable type annotations
EntityClsType = type[t.Union[entities.Entity, 'Process']]
ProjectType = str | dict | Sequence[str | dict]
FilterType = dict[str, t.Any] | qb_fields.QbFieldFilters | qb_fields.QbBoolField
OrderByType = dict | list[dict] | tuple[dict, ...]

LOGGER = AIIDA_LOGGER.getChild('querybuilder')


class Classifier(t.NamedTuple):
    """A classifier for an entity."""

    ormclass_type_string: str
    process_type_string: str | None = None


class QueryView(t.NamedTuple):
    """How a class that is not an ORM class is queried: as nodes of an ORM class, filtered and converted."""

    node_class: type[entities.Entity[t.Any, t.Any]]
    filters: dict[str, t.Any]
    convert: t.Callable[[t.Any], t.Any] | None


@t.runtime_checkable
class QueryableView(t.Protocol):
    """A class queried through the nodes it is stored as, such as a v3 ``Data`` class."""

    @classmethod
    def __aiida_query__(cls, *, include_subtypes: bool, include_unreadable: bool) -> QueryView:
        """Return the node class, filters and conversion that query this class."""


class QueryBuilder:
    """The class to query the AiiDA database.

    Usage::

        from aiida.orm.querybuilder import QueryBuilder
        qb = QueryBuilder()
        # Querying nodes:
        qb.append(Node)
        # retrieving the results:
        results = qb.all()

    """

    # This tag defines how edges are tagged (labeled) by the QueryBuilder default
    # namely tag of first entity + _EDGE_TAG_DELIM + tag of second entity
    _EDGE_TAG_DELIM = '--'
    _VALID_PROJECTION_KEYS = ('func', 'cast')

    def __init__(
        self,
        backend: StorageBackend | None = None,
        *,
        debug: bool | None = None,
        path: Sequence[str | dict[str, t.Any] | EntityClsType] | None = (),
        filters: dict[str, FilterType] | None = None,
        project: dict[str, ProjectType] | None = None,
        limit: int | None = None,
        offset: int | None = None,
        order_by: OrderByType | None = None,
        distinct: bool = False,
        project_map: dict[str, dict[str, str]] | None = None,
    ) -> None:
        """Instantiates a QueryBuilder instance.

        Which backend is used decided here based on backend-settings (taken from the user profile).
        This cannot be overridden so far by the user.

        :param debug:
            Turn on debug mode. This feature prints information on the screen about the stages
            of the QueryBuilder. Does not affect results.
        :param path:
            A list of the vertices to traverse. Leave empty if you plan on using the method
            :func:`QueryBuilder.append`.
        :param filters:
            The filters to apply. You can specify the filters here, when appending to the query
            using :func:`QueryBuilder.append` or even later using :func:`QueryBuilder.add_filter`.
            Check latter gives API-details.
        :param project:
            The projections to apply. You can specify the projections here, when appending to the query
            using :func:`QueryBuilder.append` or even later using :func:`QueryBuilder.add_projection`.
            Latter gives you API-details.
        :param limit:
            Limit the number of rows to this number. Check :func:`QueryBuilder.limit`
            for more information.
        :param offset:
            Set an offset for the results returned. Details in :func:`QueryBuilder.offset`.
        :param order_by:
            How to order the results. As the 2 above, can be set also at later stage,
            check :func:`QueryBuilder.order_by` for more information.
        :param distinct: Whether to return de-duplicated rows
        :param project_map: A mapping of the projection input-keys to the output-keys of `dict`/`iterdict`

        """
        self._backend = backend or get_manager().get_profile_storage()
        self._impl: BackendQueryBuilder = self._backend.query()

        # SERIALISABLE ATTRIBUTES
        # A list storing the path being traversed by the query
        self._path: list[PathItemType] = []
        # map tags to filters
        self._filters: dict[str, dict[str, t.Any]] = {}
        # map tags to projections: tag -> list(fields) -> func | cast -> value
        self._projections: dict[str, list[dict[str, dict[str, t.Any]]]] = {}
        # mapping: tag -> field -> return key for iterdict/dict methods
        self._project_map: dict[str, dict[str, str]] = {}
        # NOT SERIALISABLE: tag -> conversion of the nodes projected with `*`, for tags appended with a data view
        self._view_converters: dict[str, t.Callable[[t.Any], t.Any]] = {}
        # list of mappings: tag -> list(fields) -> 'order' | 'cast' -> value (str('asc' | 'desc'), str(cast_key))
        self._order_by: list[dict[str, list[dict[str, dict[str, str]]]]] = []
        self._limit: int | None = None
        self._offset: int | None = None
        self._distinct: bool = distinct

        # cache of tag mappings, populated during appends
        self._tags = _QueryTagMap()

        # Set the debug level
        if debug is not None:
            warn_deprecation(
                'The `debug` argument is deprecated. Configure the log level of the AiiDA logger instead.', version=3
            )
        else:
            debug = False

        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            self.set_debug(debug)

        # Validate & add the query path
        if not isinstance(path, (list, tuple)):
            raise TypeError('Path needs to be a tuple or a list')
        for path_spec in path:
            if isinstance(path_spec, dict):
                self.append(**path_spec)
            elif isinstance(path_spec, str):
                # Assume user means the entity_type
                self.append(entity_type=path_spec)
            else:
                self.append(cls=path_spec)
        # Validate & add projections
        self._init_project_map(project_map or {})
        projection_dict = project or {}
        if not isinstance(projection_dict, dict):
            raise TypeError('You need to provide the projections as dictionary')
        for key, projection in projection_dict.items():
            self.add_projection(key, projection)
        # Validate & add filters
        filter_dict = filters or {}
        if not isinstance(filter_dict, dict):
            raise TypeError('You need to provide the filters as dictionary')
        for key, filter in filter_dict.items():
            self.add_filter(key, filter)
        # Validate & add limit
        self.limit(limit)
        # Validate & add offset
        self.offset(offset)
        # Validate & add order_by
        if order_by:
            self.order_by(order_by)

    @property
    def backend(self) -> StorageBackend:
        """Return the backend used by the QueryBuilder."""
        return self._backend

    def as_dict(self, copy: bool = True) -> QueryDictType:
        """Convert to a JSON serialisable dictionary representation of the query."""
        data: QueryDictType = {
            'path': self._path,
            'filters': self._filters,
            'project': self._projections,
            'project_map': self._project_map,
            'order_by': self._order_by,
            'limit': self._limit,
            'offset': self._offset,
            'distinct': self._distinct,
        }
        if copy:
            return deepcopy(data)
        return data

    @property
    def queryhelp(self) -> QueryDictType:
        """ "Legacy name for ``as_dict`` method."""
        warn_deprecation('`QueryBuilder.queryhelp` is deprecated, use `QueryBuilder.as_dict()` instead', version=3)
        return self.as_dict()

    @classmethod
    def from_dict(cls, dct: dict[str, t.Any]) -> QueryBuilder:
        """Create an instance from a dictionary representation of the query."""
        return cls(**dct)

    def __repr__(self) -> str:
        """Return an unambiguous string representation of the instance."""
        params = ', '.join(f'{key}={value!r}' for key, value in self.as_dict(copy=False).items())
        return f'QueryBuilder({params})'

    def __str__(self) -> str:
        """Return a readable string representation of the instance."""
        return repr(self)

    def __deepcopy__(self, memo) -> QueryBuilder:
        """Create deep copy of the instance."""
        return type(self)(backend=self.backend, **self.as_dict())  # type: ignore[arg-type]

    def get_used_tags(self, vertices: bool = True, edges: bool = True) -> list[str]:
        """Returns a list of all the vertices that are being used.

        :param vertices: If True, adds the tags of vertices to the returned list
        :param edges: If True, adds the tags of edges to the returnend list.

        :returns: A list of tags
        """
        given_tags = []
        for idx, path in enumerate(self._path):
            if vertices:
                given_tags.append(path['tag'])
            if edges and idx > 0:
                given_tags.append(path['edge_tag'])
        return given_tags

    def _get_unique_tag(self, classifiers: list[Classifier]) -> str:
        """Using the function get_tag_from_type, I get a tag.
        I increment an index that is appended to that tag until I have an unused tag.
        This function is called in :func:`QueryBuilder.append` when no tag is given.

        :param dict classifiers:
            Classifiers, containing the string that defines the type of the AiiDA ORM class.
            For subclasses of Node, this is the Node._plugin_type_string, for other they are
            as defined as returned by :func:`QueryBuilder._get_ormclass`.

            Can also be a list of dictionaries, when multiple classes are passed to QueryBuilder.append

        :returns: A tag as a string (it is a single string also when passing multiple classes).
        """
        basetag = '-'.join([t.ormclass_type_string.rstrip('.').split('.')[-1] or 'node' for t in classifiers])
        for i in range(1, 100):
            tag = f'{basetag}_{i}'
            if tag not in self._tags:
                return tag

        raise RuntimeError('Cannot find a tag after 100 tries')

    def append(
        self,
        cls: EntityClsType | type[QueryableView] | Sequence[EntityClsType] | None = None,
        entity_type: str | Sequence[str] | None = None,
        tag: str | None = None,
        filters: FilterType | None = None,
        project: ProjectType | None = None,
        subclassing: bool = True,
        edge_tag: str | None = None,
        edge_filters: FilterType | None = None,
        edge_project: ProjectType | None = None,
        outerjoin: bool = False,
        joining_keyword: str | None = None,
        joining_value: t.Any | None = None,
        orm_base: str | None = None,
        include_subtypes: bool = False,
        include_unreadable: bool = False,
        **kwargs: t.Any,
    ) -> QueryBuilder:
        """Any iterative procedure to build the path for a graph query
        needs to invoke this method to append to the path.

        :param cls:
            The Aiida-class (or backend-class) defining the appended vertice.
            Also supports a tuple/list of classes. This results in an all instances of
            this class being accepted in a query. However the classes have to have the same orm-class
            for the joining to work. I.e. both have to subclasses of Node. Valid is::

                cls=(StructureData, Dict)

            This is invalid:

                cls=(Group, Node)

        :param entity_type: The node type of the class, if cls is not given. Also here, a tuple or list is accepted.
        :param tag:
            A unique tag. If none is given, I will create a unique tag myself.
        :param filters:
            Filters to apply for this vertex.
            See :meth:`.add_filter`, the method invoked in the background, or usage examples for details.
        :param project:
            Projections to apply. See usage examples for details.
            More information also in :meth:`.add_projection`.
        :param subclassing:
            Whether to include subclasses of the given class (default **True**).
            E.g. Specifying a ProcessNode as cls will include CalcJobNode, WorkChainNode, CalcFunctionNode, etc..
        :param edge_tag:
            The tag that the edge will get. If nothing is specified
            (and there is a meaningful edge) the default is tag1--tag2 with tag1 being the entity joining
            from and tag2 being the entity joining to (this entity).
        :param edge_filters:
            The filters to apply on the edge. Also here, details in :meth:`.add_filter`.
        :param edge_project:
            The project from the edges. API-details in :meth:`.add_projection`.
        :param outerjoin:
            If True, (default is False), will do a left outerjoin
            instead of an inner join
        :param include_subtypes:
            Only for a v3 ``Data`` class: also match the data types registered under its entry point name, such as
            ``core.array.kpoints`` for ``core.array``. ``subclassing`` does not apply to these classes.
        :param include_unreadable:
            Only for a v3 ``Data`` class: also match nodes at schema versions that the installed class cannot read.
            They are returned as raw ``DataNode`` objects.

        A v3 ``Data`` class returns its frozen data for the ``*`` projection. Project ``node`` to get the raw
        ``DataNode`` instead.

        Joining can be specified in two ways:

            - Specifying the 'joining_keyword' and 'joining_value' arguments
            - Specify a single keyword argument

        The joining keyword wil be ``with_*`` or ``direction``, depending on the joining entity type.
        The joining value is the tag name or class of the entity to join to.

        A small usage example how this can be invoked::

            qb = QueryBuilder()             # Instantiating empty querybuilder instance
            qb.append(cls=StructureData)    # First item is StructureData node
            # The
            # next node in the path is a PwCalculation, with
            # the structure joined as an input
            qb.append(
                cls=PwCalculation,
                with_incoming=StructureData
            )

        :return: self
        """
        # INPUT CHECKS ##########################
        # This function can be called by users, so I am checking the input now.
        # First of all, let's make sure the specified the class or the type (not both)

        if cls is not None and entity_type is not None:
            msg = f'You cannot specify both a class ({cls}) and a entity_type ({entity_type})'
            raise ValueError(msg)

        if cls is None and entity_type is None:
            raise ValueError('You need to specify at least a class or a entity_type')

        # Let's check if it is a valid class or type
        if cls:
            if isinstance(cls, (list, tuple)):
                for sub_cls in cls:
                    if not inspect_isclass(sub_cls):
                        msg = f"{sub_cls} was passed with kw 'cls', but is not a class"
                        raise TypeError(msg)
            elif not inspect_isclass(cls):
                msg = f"{cls} was passed with kw 'cls', but is not a class"
                raise TypeError(msg)
        elif entity_type is not None:
            if isinstance(entity_type, (list, tuple)):
                for sub_type in entity_type:
                    if not isinstance(sub_type, str):
                        msg = f'{sub_type} was passed as entity_type, but is not a string'
                        raise TypeError(msg)
            elif not isinstance(entity_type, str):
                msg = f'{entity_type} was passed as entity_type, but is not a string'
                raise TypeError(msg)

        view: QueryView | None = None
        view_cls: type | None = None
        entity_cls: EntityClsType | Sequence[EntityClsType] | None
        if isinstance(cls, type) and isinstance(cls, QueryableView):
            view_cls = cls
            view = cls.__aiida_query__(include_subtypes=include_subtypes, include_unreadable=include_unreadable)
            entity_cls = view.node_class
            if project == 'node' or (isinstance(project, (list, tuple)) and 'node' in project):
                project = [
                    '*' if item == 'node' else item for item in ([project] if isinstance(project, str) else project)
                ]
                view = QueryView(view.node_class, view.filters, None)
        elif include_subtypes or include_unreadable:
            msg = '`include_subtypes` and `include_unreadable` apply only to v3 `Data` classes'
            raise ValueError(msg)
        else:
            entity_cls = t.cast('EntityClsType | Sequence[EntityClsType] | None', cls)

        ormclass, classifiers = _get_ormclass(entity_cls, entity_type)

        # TAG #################################
        # Let's get a tag
        if tag:
            if self._EDGE_TAG_DELIM in tag:
                msg = f'tag cannot contain {self._EDGE_TAG_DELIM}\nsince this is used as a delimiter for links'
                raise ValueError(msg)
            if tag in self._tags:
                msg = f'This tag ({tag}) is already in use'
                raise ValueError(msg)
        else:
            tag = self._get_unique_tag(classifiers)

        # Checks complete
        # This is where I start doing changes to self!
        # Now, several things can go wrong along the way, so I need to split into
        # atomic blocks that I can reverse if something goes wrong.

        # TAG ALIASING ##############################
        try:
            self._tags.add(tag, ormclass, view_cls or entity_cls)
        except Exception as exception:
            LOGGER.debug('Exception caught in append, cleaning up: %s', exception)
            self._tags.remove(tag)
            raise

        # FILTERS ######################################
        try:
            self._filters[tag] = {}
            # Subclassing is currently only implemented for the `Node` and `Group` classes.
            # So for those cases we need to construct the correct filters,
            # corresponding to the provided classes and value of `subclassing`.
            if ormclass == EntityTypes.NODE:
                self._add_node_type_filter(tag, classifiers, subclassing)
                self._add_process_type_filter(tag, classifiers, subclassing)

            elif ormclass == EntityTypes.GROUP:
                self._add_group_type_filter(tag, classifiers, subclassing)

            if view is not None:
                self.add_filter(tag, view.filters)

            # The order has to be first _add_node_type_filter and then add_filter.
            # If the user adds a query on the type column, it overwrites what I did
            # if the user specified a filter, add it:
            if filters is not None:
                self.add_filter(tag, filters)
        except Exception as exception:
            LOGGER.debug('Exception caught in append, cleaning up: %s', exception)
            self._tags.remove(tag)
            self._filters.pop(tag)
            raise

        # PROJECTIONS ##############################
        try:
            self._projections[tag] = []
            if project is not None:
                self.add_projection(tag, project)
        except Exception as exception:
            LOGGER.debug('Exception caught in append, cleaning up: %s', exception)
            self._tags.remove(tag)
            self._filters.pop(tag)
            self._projections.pop(tag)
            raise exception

        # JOINING #####################################

        try:
            # Get the functions that are implemented:
            spec_to_function_map = set(EntityRelationships[ormclass.value])
            if ormclass == EntityTypes.NODE:
                # 'direction 'was an old implementation, which is now converted below to with_outgoing or with_incoming
                spec_to_function_map.add('direction')
            for key, val in kwargs.items():
                if key not in spec_to_function_map:
                    msg = (
                        f"'{key}' is not a valid keyword for {ormclass.value!r} joining specification\n"
                        f'Valid keywords are: {spec_to_function_map or []!r}'
                    )
                    raise ValueError(msg)
                if joining_keyword:
                    msg = (
                        'You already specified joining specification '
                        f'{joining_keyword}\nBut you now also want to specify {key}'
                    )
                    raise ValueError(msg)

                joining_keyword = key
                if joining_keyword == 'direction':
                    if not isinstance(val, int):
                        raise TypeError('direction=n expects n to be an integer')
                    try:
                        if val < 0:
                            joining_keyword = 'with_outgoing'
                        elif val > 0:
                            joining_keyword = 'with_incoming'
                        else:
                            raise ValueError('direction=0 is not valid')
                        joining_value = self._path[-abs(val)]['tag']
                    except IndexError as exc:
                        msg = f'You have specified a non-existent entity with\ndirection={joining_value}\n{exc}\n'
                        raise ValueError(msg)
                else:
                    joining_value = self._tags.get(val)

            if joining_keyword is None and len(self._path) > 0:
                # the default is that this vertice is 'with_incoming' as the previous one
                if ormclass == EntityTypes.NODE:
                    joining_keyword = 'with_incoming'
                else:
                    joining_keyword = 'with_node'
                joining_value = self._path[-1]['tag']

        except Exception as exception:
            LOGGER.debug('Exception caught in append (part filters), cleaning up: %s', exception)
            self._tags.remove(tag)
            self._filters.pop(tag)
            self._projections.pop(tag)
            # There's not more to clean up here!
            raise exception

        # EDGES #################################
        if len(self._path) > 0:
            joining_value = t.cast(str, joining_value)
            try:
                if edge_tag is None:
                    edge_destination_tag = self._tags.get(joining_value)
                    edge_tag = edge_destination_tag + self._EDGE_TAG_DELIM + tag
                elif edge_tag in self._tags:
                    msg = f'The tag {edge_tag} is already in use'
                    raise ValueError(msg)
                LOGGER.debug('edge_tag chosen: %s', edge_tag)

                # edge tags do not have an ormclass
                self._tags.add(edge_tag)

                # Filters on links:
                # Beware, I alway add this entry now, but filtering here might be
                # non-sensical, since this ONLY works for m2m relationship where
                # I go through a different table
                self._filters[edge_tag] = {}
                if edge_filters is not None:
                    self.add_filter(edge_tag, edge_filters)
                # Projections on links
                self._projections[edge_tag] = []
                if edge_project is not None:
                    self.add_projection(edge_tag, edge_project)
            except Exception as exception:
                LOGGER.debug('Exception caught in append (part joining), cleaning up %s', exception)
                self._tags.remove(tag)
                self._filters.pop(tag)
                self._projections.pop(tag)
                if edge_tag is not None:
                    self._tags.remove(edge_tag)
                    self._filters.pop(edge_tag, None)
                    self._projections.pop(edge_tag, None)
                # There's not more to clean up here!
                raise exception

        # EXTENDING THE PATH #################################
        # Note: 'type' being a list is a relict of an earlier implementation
        # Could simply pass all classifiers here.
        path_type: list[str] | str
        if len(classifiers) > 1:
            path_type = [c.ormclass_type_string for c in classifiers]
        else:
            path_type = classifiers[0].ormclass_type_string

        self._path.append(
            {
                'entity_type': path_type,
                'orm_base': ormclass.value,  # type: ignore[typeddict-item]
                'tag': tag,
                # for the first item joining_keyword/joining_value can be None,
                # but after they always default to 'with_incoming' of the previous item
                'joining_keyword': joining_keyword,  # type: ignore[typeddict-item]
                'joining_value': joining_value,  # type: ignore[typeddict-item]
                # same for edge_tag for which a default is applied
                'edge_tag': edge_tag,  # type: ignore[typeddict-item]
                'outerjoin': outerjoin,
            }
        )
        if view is not None and view.convert is not None:
            self._view_converters[tag] = view.convert

        return self

    def _init_project_map(self, project_map: dict[str, dict[str, str]]) -> None:
        """Set the project map.

        Note, this is a private method,
        since the user should not override what is set by projected QbFields.

        :param dict project_map: The project map.
        """
        if not isinstance(project_map, dict):
            raise TypeError('project_map must be a dict')
        for key, val in project_map.items():
            if not isinstance(key, str):
                raise TypeError('project_map keys must be strings')
            if not isinstance(val, dict):
                raise TypeError('project_map values must be dicts')
        self._project_map = project_map

    def order_by(self, order_by: OrderByType) -> QueryBuilder:
        """Set the entity to order by

        :param order_by:
            This is a list of items, where each item is a dictionary specifies
            what to sort for an entity

        In each dictionary in that list, keys represent valid tags of
        entities (tables), and values are list of columns.

        Usage::

            #Sorting by id (ascending):
            qb = QueryBuilder()
            qb.append(Node, tag='node')
            qb.order_by({'node':['id']})

            # or
            #Sorting by id (ascending):
            qb = QueryBuilder()
            qb.append(Node, tag='node')
            qb.order_by({'node':[{'id':{'order':'asc'}}]})

            # for descending order:
            qb = QueryBuilder()
            qb.append(Node, tag='node')
            qb.order_by({'node':[{'id':{'order':'desc'}}]})

            # or (shorter)
            qb = QueryBuilder()
            qb.append(Node, tag='node')
            qb.order_by({'node':[{'id':'desc'}]})
        """
        self._order_by = []
        allowed_keys = ('cast', 'order')
        possible_orders = ('asc', 'desc')

        if not isinstance(order_by, (list, tuple)):
            order_by = [order_by]

        for order_spec in order_by:
            if not isinstance(order_spec, dict):
                msg = (  # type: ignore[unreachable]
                    f'Invalid input for order_by statement: {order_spec!r}\n'
                    'Expecting a dictionary like: {tag: field} or {tag: [field1, field2, ...]}'
                )
                raise TypeError(msg)
            _order_spec: dict = {}
            for tagspec, items_to_order_by in order_spec.items():
                if not isinstance(items_to_order_by, (tuple, list)):
                    items_to_order_by = [items_to_order_by]  # noqa: PLW2901
                tag = self._tags.get(tagspec)
                _order_spec[tag] = []
                for item_to_order_by in items_to_order_by:
                    if isinstance(item_to_order_by, str):
                        item_to_order_by = {item_to_order_by: {}}  # noqa: PLW2901
                    elif isinstance(item_to_order_by, qb_fields.QbField):
                        item_to_order_by = {item_to_order_by.backend_key: {}}  # noqa: PLW2901
                    elif isinstance(item_to_order_by, dict):
                        pass
                    else:
                        msg = (
                            f'Cannot deal with input to order_by {item_to_order_by}\nof type{type(item_to_order_by)}\n'
                        )
                        raise ValueError(msg)
                    for entityname, orderspec in item_to_order_by.items():
                        # if somebody specifies eg {'node':{'id':'asc'}}
                        # tranform to {'node':{'id':{'order':'asc'}}}

                        if isinstance(orderspec, str):
                            this_order_spec = {'order': orderspec}
                        elif isinstance(orderspec, dict):
                            this_order_spec = orderspec
                        else:
                            msg = (
                                'I was expecting a string or a dictionary\nYou provided '
                                f'{type(orderspec)} {orderspec}\n'
                            )
                            raise TypeError(msg)
                        for key in this_order_spec:
                            if key not in allowed_keys:
                                raise ValueError(
                                    'The allowed keys for an order specification\nare {}\n{} is not valid\n'.format(
                                        ', '.join(allowed_keys), key
                                    )
                                )
                        this_order_spec['order'] = this_order_spec.get('order', 'asc')
                        if this_order_spec['order'] not in possible_orders:
                            raise ValueError(
                                'You gave {} as an order parameters,\n'
                                'but it is not a valid order parameter\n'
                                'Valid orders are: {}\n'
                                ''.format(this_order_spec['order'], possible_orders)
                            )
                        item_to_order_by[entityname] = this_order_spec

                    _order_spec[tag].append(item_to_order_by)

            self._order_by.append(_order_spec)
        return self

    def add_filter(self, tagspec: str | EntityClsType, filter_spec: FilterType) -> QueryBuilder:
        """Adding a filter to my filters.

        :param tagspec: A tag string or an ORM class which maps to an existing tag
        :param filter_spec: The specifications for the filter, has to be a dictionary

        Usage::

            qb = QueryBuilder()         # Instantiating the QueryBuilder instance
            qb.append(Node, tag='node') # Appending a Node
            #let's put some filters:
            qb.add_filter('node',{'id':{'>':12}})
            # 2 filters together:
            qb.add_filter('node',{'label':'foo', 'uuid':{'like':'ab%'}})
            # Now I am overriding the first filter I set:
            qb.add_filter('node',{'id':13})
        """
        filters = self._process_filters(filter_spec)
        tag = self._tags.get(tagspec)
        self._filters[tag].update(filters)
        return self

    @staticmethod
    def _process_filters(filters: FilterType) -> dict[str, t.Any]:
        """Process filters."""
        if isinstance(filters, qb_fields.QbBoolField):
            filters = filters.as_filter()
        if not isinstance(filters, (dict, qb_fields.QbFieldFilters)):
            raise TypeError('Filters must be either a dictionary or QbFieldFilters')

        processed_filters = {}

        for key, value in filters.items():
            if isinstance(value, entities.Entity):
                # Convert to be the id of the joined entity because we can't query
                # for the object instance directly
                processed_filters[f'{key}_id'] = value.pk
            elif isinstance(key, qb_fields.QbField):
                processed_filters[key.backend_key] = value
            else:
                processed_filters[key] = value

        return processed_filters

    def _add_node_type_filter(self, tagspec: str, classifiers: list[Classifier], subclassing: bool):
        """Add a filter based on node type.

        :param tagspec: The tag, which has to exist already as a key in self._filters
        :param classifiers: a dictionary with classifiers
        :param subclassing: if True, allow for subclasses of the ormclass
        """
        if len(classifiers) > 1:
            # If a list was passed to QueryBuilder.append, this propagates to a list in the classifiers
            entity_type_filter: dict = {'or': []}
            for classifier in classifiers:
                entity_type_filter['or'].append(_get_node_type_filter(classifier, subclassing))
        else:
            entity_type_filter = _get_node_type_filter(classifiers[0], subclassing)

        self.add_filter(tagspec, {'node_type': entity_type_filter})

    def _add_process_type_filter(self, tagspec: str, classifiers: list[Classifier], subclassing: bool) -> None:
        """Add a filter based on process type.

        :param tagspec: The tag, which has to exist already as a key in self._filters
        :param classifiers: a dictionary with classifiers
        :param subclassing: if True, allow for subclasses of the process type

        Note: This function handles the case when process_type_string is None.
        """
        if len(classifiers) > 1:
            # If a list was passed to QueryBuilder.append, this propagates to a list in the classifiers
            process_type_filter: dict = {'or': []}
            for classifier in classifiers:
                if classifier.process_type_string is not None:
                    process_type_filter['or'].append(_get_process_type_filter(classifier, subclassing))

            if len(process_type_filter['or']) > 0:
                self.add_filter(tagspec, {'process_type': process_type_filter})

        elif classifiers[0].process_type_string is not None:
            process_type_filter = _get_process_type_filter(classifiers[0], subclassing)
            self.add_filter(tagspec, {'process_type': process_type_filter})

    def _add_group_type_filter(self, tagspec: str, classifiers: list[Classifier], subclassing: bool) -> None:
        """Add a filter based on group type.

        :param tagspec: The tag, which has to exist already as a key in self._filters
        :param classifiers: a dictionary with classifiers
        :param subclassing: if True, allow for subclasses of the ormclass
        """
        if len(classifiers) > 1:
            # If a list was passed to QueryBuilder.append, this propagates to a list in the classifiers
            type_string_filter: dict = {'or': []}
            for classifier in classifiers:
                type_string_filter['or'].append(_get_group_type_filter(classifier, subclassing))
        else:
            type_string_filter = _get_group_type_filter(classifiers[0], subclassing)

        self.add_filter(tagspec, {'type_string': type_string_filter})

    def add_projection(self, tag_spec: str | EntityClsType, projection_spec: ProjectType) -> None:
        r"""Adds a projection

        :param tag_spec: A tag string or an ORM class which maps to an existing tag
        :param projection_spec:
            The specification for the projection.
            A projection is a list of dictionaries, with each dictionary
            containing key-value pairs where the key is database entity
            (e.g. a column / an attribute) and the value is (optional)
            additional information on how to process this database entity.

        If the given *projection_spec* is not a list, it will be expanded to
        a list.
        If the listitems are not dictionaries, but strings (No additional
        processing of the projected results desired), they will be expanded to
        dictionaries.

        Usage::

            qb = QueryBuilder()
            qb.append(StructureData, tag='struc')

            # Will project the uuid and the kinds
            qb.add_projection('struc', ['uuid', 'attributes.kinds'])

        The above example will project the uuid and the kinds-attribute of all matching structures.
        There are 2 (so far) special keys.

        The single star *\** will project the *ORM-instance*::

            qb = QueryBuilder()
            qb.append(StructureData, tag='struc')
            # Will project the ORM instance
            qb.add_projection('struc', '*')
            print type(qb.first()[0])
            # >>> aiida.orm.nodes.data.structure.StructureData

        The double star ``**`` projects all possible projections of this entity:

            QueryBuilder().append(StructureData,tag='s', project='**').limit(1).dict()[0]['s'].keys()

            # >>> 'user_id, description, ctime, label, extras, mtime, id, attributes, dbcomputer_id, type, uuid'

        Be aware that the result of ``**`` depends on the backend implementation.

        """
        tag = self._tags.get(tag_spec)
        _projections = []
        LOGGER.debug('Adding projection of %s: %s', tag_spec, projection_spec)

        def _update_project_map(projection: qb_fields.QbField):
            """Return the DB field to use, or a tuple of the DB field to use and the key to return."""
            if projection.backend_key != projection.key:
                self._project_map.setdefault(tag, {})
                self._project_map[tag][projection.backend_key] = projection.key
            return projection.backend_key

        if not isinstance(projection_spec, (list, tuple)):
            projection_spec = [projection_spec]  # type: ignore[list-item]
        for projection in projection_spec:
            if isinstance(projection, dict):
                _thisprojection = {
                    _update_project_map(key) if isinstance(key, qb_fields.QbField) else key: value
                    for key, value in projection.items()
                }
            elif isinstance(projection, str):
                _thisprojection = {projection: {}}
            elif isinstance(projection, qb_fields.QbField):
                _thisprojection = {_update_project_map(projection): {}}
            elif isinstance(projection, qb_fields.QbFields):
                _thisprojection = {_update_project_map(projection[name]): {} for name in projection}
            else:
                msg = f'Cannot deal with projection specification {projection}\n'
                raise ValueError(msg)
            for spec in _thisprojection.values():
                if not isinstance(spec, dict):
                    msg = f'\nThe value of a key-value pair in a projection\nhas to be a dictionary\nYou gave: {spec}\n'
                    raise TypeError(msg)

                for key, val in spec.items():
                    if key not in self._VALID_PROJECTION_KEYS:
                        msg = f'{key} is not a valid key {self._VALID_PROJECTION_KEYS}'
                        raise ValueError(msg)
                    if not isinstance(val, str):
                        msg = f'{val} has to be a string'
                        raise TypeError(msg)
            _projections.append(_thisprojection)
        LOGGER.debug('projections have become: %s', _projections)
        self._projections[tag] = _projections

    def set_debug(self, debug: bool) -> QueryBuilder:
        """Run in debug mode. This does not affect functionality, but prints intermediate stages
        when creating a query on screen.

        :param debug: Turn debug on or off
        """
        warn_deprecation(
            '`QueryBuilder.set_debug` is deprecated. Configure the log level of the AiiDA logger instead.', version=3
        )
        if not isinstance(debug, bool):
            raise TypeError('I expect a boolean')
        self._debug = debug

        return self

    def debug(self, msg: str, *objects: t.Any) -> None:
        """Log debug message.

        objects will passed to the format string, e.g. ``msg % objects``
        """
        warn_deprecation('`QueryBuilder.debug` is deprecated.', version=3)
        if self._debug:
            print(f'DEBUG: {msg}' % objects)

    def limit(self, limit: int | None) -> QueryBuilder:
        """Set the limit (nr of rows to return)

        :param limit: integers of number of rows of rows to return
        """
        if (limit is not None) and (not isinstance(limit, int)):
            raise TypeError('The limit has to be an integer, or None')
        self._limit = limit
        return self

    def offset(self, offset: int | None) -> QueryBuilder:
        """Set the offset. If offset is set, that many rows are skipped before returning.
        *offset* = 0 is the same as omitting setting the offset.
        If both offset and limit appear,
        then *offset* rows are skipped before starting to count the *limit* rows
        that are returned.

        :param offset: integers of nr of rows to skip
        """
        if (offset is not None) and (not isinstance(offset, int)):
            raise TypeError('offset has to be an integer, or None')
        self._offset = offset
        return self

    def distinct(self, value: bool = True) -> QueryBuilder:
        """Asks for distinct rows, which is the same as asking the backend to remove
        duplicates.
        Does not execute the query!

        If you want a distinct query::

            qb = QueryBuilder()
            # append stuff!
            qb.append(...)
            qb.append(...)
            ...
            qb.distinct().all() #or
            qb.distinct().dict()

        :returns: self
        """
        if not isinstance(value, bool):
            msg = f'distinct() takes a boolean as parameter, not {value!r}'  # type: ignore[unreachable]
            raise TypeError(msg)
        self._distinct = value
        return self

    def inputs(self, **kwargs: t.Any) -> QueryBuilder:
        """Join to inputs of previous vertice in path.

        :returns: self
        """
        from aiida.orm import Node

        join_to = self._path[-1]['tag']
        cls = kwargs.pop('cls', Node)
        self.append(cls=cls, with_outgoing=join_to, **kwargs)
        return self

    def outputs(self, **kwargs: t.Any) -> QueryBuilder:
        """Join to outputs of previous vertice in path.

        :returns: self
        """
        from aiida.orm import Node

        join_to = self._path[-1]['tag']
        cls = kwargs.pop('cls', Node)
        self.append(cls=cls, with_incoming=join_to, **kwargs)
        return self

    def children(self, **kwargs: t.Any) -> QueryBuilder:
        """Join to children/descendants of previous vertice in path.

        :returns: self
        """
        from aiida.orm import Node

        join_to = self._path[-1]['tag']
        cls = kwargs.pop('cls', Node)
        self.append(cls=cls, with_ancestors=join_to, **kwargs)
        return self

    def parents(self, **kwargs: t.Any) -> QueryBuilder:
        """Join to parents/ancestors of previous vertice in path.

        :returns: self
        """
        from aiida.orm import Node

        join_to = self._path[-1]['tag']
        cls = kwargs.pop('cls', Node)
        self.append(cls=cls, with_descendants=join_to, **kwargs)
        return self

    def as_sql(self, inline: bool = False) -> str:
        """Convert the query to an SQL string representation.

        .. warning::

            This method should be used for debugging purposes only,
            since normally sqlalchemy will handle this process internally.

        :params inline: Inline bound parameters (this is normally handled by the Python DB-API).
        """
        return self._impl.as_sql(data=self.as_dict(), inline=inline)

    def analyze_query(self, execute: bool = True, verbose: bool = False) -> str:
        """Return the query plan, i.e. a list of SQL statements that will be executed.

        See: https://www.postgresql.org/docs/11/sql-explain.html

        :params execute: Carry out the command and show actual run times and other statistics.
        :params verbose: Display additional information regarding the plan.
        """
        return self._impl.analyze_query(data=self.as_dict(), execute=execute, verbose=verbose)

    def _column_converters(self) -> list[t.Callable[[t.Any], t.Any] | None]:
        """Return, for each column of a result row, the conversion of a data view, if any.

        The columns follow the backend's order: the projections of each vertex in path order, then those of the edges.
        """
        if not self._view_converters:
            return []
        if not any(self._projections.values()):
            return [self._view_converters.get(self._path[-1]['tag'])]
        converters: list[t.Callable[[t.Any], t.Any] | None] = []
        for vertex in self._path:
            tag = vertex['tag']
            for projection in self._projections.get(tag, []):
                key = next(iter(projection))
                converters.append(self._view_converters.get(tag) if key == '*' else None)
        return converters

    def _convert_row(self, row: list[t.Any], converters: list[t.Callable[[t.Any], t.Any] | None]) -> list[t.Any]:
        row = [self._get_aiida_entity_res(item) for item in row]
        for index, converter in enumerate(converters):
            if converter is not None and row[index] is not None:
                row[index] = converter(row[index])
        return row

    @staticmethod
    def _get_aiida_entity_res(value) -> t.Any:
        """Convert a projected query result to front end class if it is an instance of a `BackendEntity`.

        Values that are not an `BackendEntity` instance will be returned unaltered

        :param value: a projected query result to convert
        :return: the converted value
        """
        try:
            return convert.get_orm_entity(value)
        except TypeError:
            return value

    @t.overload
    def first(self, flat: t.Literal[False] = False) -> list[t.Any] | None: ...

    @t.overload
    def first(self, flat: t.Literal[True]) -> t.Any | None: ...

    def first(self, flat: bool = False) -> list[t.Any] | t.Any | None:
        """Return the first result of the query.

        Calling ``first`` results in an execution of the underlying query.

        Note, this may change if several rows are valid for the query, as persistent ordering is not guaranteed unless
        explicitly specified.

        :param flat: if True, return just the projected quantity if there is just a single projection.
        :returns: One row of results as a list, or None if no result returned.
        """
        result = self._impl.first(self.as_dict())

        if result is None:
            return None

        result = self._convert_row(result, self._column_converters())

        if flat and len(result) == 1:
            return result[0]

        return result

    def count(self) -> int:
        """Counts the number of rows returned by the backend.

        :returns: the number of rows as an integer
        """
        return self._impl.count(self.as_dict())

    def iterall(self, batch_size: int | None = 100) -> Iterable[list[t.Any]]:
        """Same as :meth:`.all`, but returns a generator.
        Be aware that this is only safe if no commit will take place during this
        transaction. You might also want to read the SQLAlchemy documentation on
        https://docs.sqlalchemy.org/en/14/orm/query.html#sqlalchemy.orm.Query.yield_per

        :param batch_size:
            The size of the batches to ask the backend to batch results in subcollections.
            You can optimize the speed of the query by tuning this parameter.

        :returns: a generator of lists
        """
        converters = self._column_converters()
        for item in self._impl.iterall(self.as_dict(), batch_size):
            # Convert to AiiDA frontend entities (if they are such), and data views to their frozen data
            yield self._convert_row(item, converters)

    def iterdict(self, batch_size: int | None = 100) -> Iterable[dict[str, dict[str, t.Any]]]:
        """Same as :meth:`.dict`, but returns a generator.
        Be aware that this is only safe if no commit will take place during this
        transaction. You might also want to read the SQLAlchemy documentation on
        https://docs.sqlalchemy.org/en/14/orm/query.html#sqlalchemy.orm.Query.yield_per

        :param batch_size:
            The size of the batches to ask the backend to batch results in subcollections.
            You can optimize the speed of the query by tuning this parameter.

        :returns: a generator of dictionaries
        """
        for item in self._impl.iterdict(self.as_dict(), batch_size):
            for tag, projected in item.items():
                for key, value in projected.items():
                    projected[key] = self._get_aiida_entity_res(value)
                converter = self._view_converters.get(tag)
                if converter is not None and projected.get('*') is not None:
                    projected['*'] = converter(projected['*'])

            yield item

    @t.overload
    def all(self, batch_size: int | None = None, flat: t.Literal[False] = False) -> list[list[t.Any]]: ...

    @t.overload
    def all(self, batch_size: int | None = None, flat: t.Literal[True] = True) -> list[t.Any]: ...

    def all(self, batch_size: int | None = None, flat: bool = False) -> list[list[t.Any]] | list[t.Any]:
        """Executes the full query with the order of the rows as returned by the backend.

        The order inside each row is given by the order of the vertices in the path and the order of the projections for
        each vertex in the path.

        :param batch_size: the size of the batches to ask the backend to batch results in subcollections. You can
            optimize the speed of the query by tuning this parameter. Leave the default `None` if speed is not critical
            or if you don't know what you're doing.
        :param flat: return the result as a flat list of projected entities without sub lists.
        :returns: a list of lists of all projected entities.
        """
        matches = list(self.iterall(batch_size=batch_size))

        if not flat:
            return matches

        return [projection for entry in matches for projection in entry]

    def one(self) -> list[t.Any]:
        """Executes the query asking for exactly one results.

        Will raise an exception if this is not the case:

        :raises: MultipleObjectsError if more then one row can be returned
        :raises: NotExistent if no result was found
        """
        from aiida.common.exceptions import MultipleObjectsError, NotExistent

        limit = self._limit
        self.limit(2)
        try:
            res = self.all()
        finally:
            self.limit(limit)
        if len(res) > 1:
            raise MultipleObjectsError('More than one result was found')
        elif len(res) == 0:
            raise NotExistent('No result was found')
        return res[0]

    def dict(self, batch_size: int | None = None) -> list[dict[str, dict[str, t.Any]]]:
        """Executes the full query with the order of the rows as returned by the backend.
        the order inside each row is given by the order of the vertices in the path
        and the order of the projections for each vertice in the path.

        :param batch_size:
            The size of the batches to ask the backend to batch results in subcollections.
            You can optimize the speed of the query by tuning this parameter.
            Leave the default (*None*) if speed is not critical or if you don't know what you're doing!

        :returns: A list of dictionaries of all projected entities: tag -> field -> value

        Usage::

            qb = QueryBuilder()
            qb.append(
                StructureData,
                tag='structure',
                filters={'uuid':{'==':myuuid}},
            )
            qb.append(
                Node,
                with_ancestors='structure',
                project=['entity_type', 'id'],  # returns entity_type (string) and id (string)
                tag='descendant'
            )

            # Return the dictionaries:
            print "qb.iterdict()"
            for d in qb.iterdict():
                print '>>>', d

        results in the following output::

            qb.iterdict()
            >>> {'descendant': {
                    'entity_type': 'calculation.job.quantumespresso.pw.PwCalculation.',
                    'id': 7716}
                }
            >>> {'descendant': {
                    'entity_type': 'data.remote.RemoteData.',
                    'id': 8510}
                }

        """
        return list(self.iterdict(batch_size=batch_size))


def _get_ormclass(
    cls: EntityClsType | Sequence[EntityClsType] | None, entity_type: str | Sequence[str] | None
) -> tuple[EntityTypes, list[Classifier]]:
    """Get ORM classifiers from either class(es) or ormclass_type_string(s).

    :param cls: a class or tuple/set/list of classes that are either AiiDA ORM classes or backend ORM classes.
    :param ormclass_type_string: type string for ORM class

    :returns: the ORM class as well as a dictionary with additional classifier strings

    Handles the case of lists as well.
    """
    if cls is not None:
        func = _get_ormclass_from_cls
        input_info = cls
    elif entity_type is not None:
        func = _get_ormclass_from_str  # type: ignore[assignment]
        input_info = entity_type  # type: ignore[assignment]
    else:
        raise ValueError('Neither cls nor entity_type specified')

    if isinstance(input_info, str) or not isinstance(input_info, Sequence):  # type: ignore[redundant-expr]
        input_info = (input_info,)

    ormclass = EntityTypes.NODE
    classifiers = []

    for index, classifier in enumerate(input_info):
        new_ormclass, new_classifiers = func(classifier)
        if index:
            # check consistency with previous item
            if new_ormclass != ormclass:
                raise ValueError('Non-matching types have been passed as list/tuple/set.')
        else:
            ormclass = new_ormclass

        classifiers.append(new_classifiers)

    return ormclass, classifiers


def _get_ormclass_from_cls(cls: EntityClsType) -> tuple[EntityTypes, Classifier]:
    """Return the correct classifiers for the QueryBuilder from an ORM class.

    :param cls: an AiiDA ORM class or backend ORM class.
    :param query: an instance of the appropriate QueryBuilder backend.
    :returns: the ORM class as well as a dictionary with additional classifier strings

    Note: the ormclass_type_string is currently hardcoded for group, computer etc. One could instead use something like
        aiida.orm.utils.node.get_type_string_from_class(cls.__module__, cls.__name__)
    """
    # Note: Unable to move this import to the top of the module for some reason
    from aiida.engine import Process
    from aiida.orm import authinfos, comments, computers, groups, logs, nodes, users
    from aiida.orm.utils.node import is_valid_node_type_string

    classifiers: Classifier

    if issubclass(cls, nodes.Node):
        classifiers = Classifier(cls.class_node_type)
        ormclass = EntityTypes.NODE
    elif issubclass(cls, groups.Group):
        type_string = cls._type_string
        assert type_string is not None, 'Group not registered as entry point'
        classifiers = Classifier(GROUP_ENTITY_TYPE_PREFIX + type_string)
        ormclass = EntityTypes.GROUP
    elif issubclass(cls, computers.Computer):
        classifiers = Classifier('computer')
        ormclass = EntityTypes.COMPUTER
    elif issubclass(cls, users.User):
        classifiers = Classifier('user')
        ormclass = EntityTypes.USER
    elif issubclass(cls, authinfos.AuthInfo):
        classifiers = Classifier('authinfo')
        ormclass = EntityTypes.AUTHINFO
    elif issubclass(cls, comments.Comment):
        classifiers = Classifier('comment')
        ormclass = EntityTypes.COMMENT
    elif issubclass(cls, logs.Log):
        classifiers = Classifier('log')
        ormclass = EntityTypes.LOG

    # Process
    # This is a special case, since Process is not an ORM class.
    # We need to deduce the ORM class used by the Process.
    elif issubclass(cls, Process):
        classifiers = Classifier(cls._node_class._plugin_type_string, cls.build_process_type())
        ormclass = EntityTypes.NODE

    else:
        msg = f'I do not know what to do with {cls}'
        raise ValueError(msg)

    if ormclass == EntityTypes.NODE:
        is_valid_node_type_string(classifiers.ormclass_type_string, raise_on_false=True)

    return ormclass, classifiers


def _get_ormclass_from_str(type_string: str) -> tuple[EntityTypes, Classifier]:
    """Return the correct classifiers for the QueryBuilder from an ORM type string.

    :param type_string: type string for ORM class
    :param query: an instance of the appropriate QueryBuilder backend.
    :returns: the ORM class as well as a dictionary with additional classifier strings
    """
    from aiida.orm.utils.node import is_valid_node_type_string

    classifiers: Classifier
    type_string_lower = type_string.lower()

    if type_string_lower.startswith(GROUP_ENTITY_TYPE_PREFIX):
        classifiers = Classifier('group.core')
        ormclass = EntityTypes.GROUP
    elif type_string_lower == EntityTypes.COMPUTER.value:
        classifiers = Classifier('computer')
        ormclass = EntityTypes.COMPUTER
    elif type_string_lower == EntityTypes.USER.value:
        classifiers = Classifier('user')
        ormclass = EntityTypes.USER
    elif type_string_lower == EntityTypes.LINK.value:
        classifiers = Classifier('link')
        ormclass = EntityTypes.LINK
    else:
        # At this point, we assume it is a node. The only valid type string then is a string
        # that matches exactly the _plugin_type_string of a node class
        is_valid_node_type_string(type_string, raise_on_false=True)
        classifiers = Classifier(type_string)
        ormclass = EntityTypes.NODE

    return ormclass, classifiers


def _get_node_type_filter(classifiers: Classifier, subclassing: bool) -> dict:
    """Return filter dictionaries given a set of classifiers.

    :param classifiers: a dictionary with classifiers (note: does *not* support lists)
    :param subclassing: if True, allow for subclasses of the ormclass

    :returns: dictionary in QueryBuilder filter language to pass into {"type": ... }
    """
    from aiida.common.escaping import escape_for_sql_like
    from aiida.orm.nodes.data.container import DataContainer
    from aiida.orm.utils.node import get_query_type_from_type_string
    from aiida.storage.ownership import CONTAINER_NODE_TYPES

    value = classifiers.ormclass_type_string

    if not subclassing:
        return {'==': value}

    # The closed container types retain their existing identifiers rather than sharing a module prefix.
    if value == DataContainer.class_node_type:
        return {'in': sorted(CONTAINER_NODE_TYPES)}

    # Note: the query_type_string always ends with a dot. This ensures that "like {str}%" matches *only*
    # the query type string
    return {'like': f'{escape_for_sql_like(get_query_type_from_type_string(value))}%'}


def _get_process_type_filter(classifiers: Classifier, subclassing: bool) -> dict:
    """Return filter dictionaries given a set of classifiers.

    :param classifiers: a dictionary with classifiers (note: does *not* support lists)
    :param subclassing: if True, allow for subclasses of the process type
            This is activated only, if an entry point can be found for the process type
            (as well as for a selection of built-in process types)


    :returns: dictionary in QueryBuilder filter language to pass into {"process_type": ... }
    """
    from aiida.common.escaping import escape_for_sql_like
    from aiida.common.warnings import AiidaEntryPointWarning
    from aiida.engine.processes.process import get_query_string_from_process_type_string

    value = classifiers.process_type_string
    assert value is not None
    filters: dict[str, t.Any]

    if not subclassing:
        filters = {'==': value}
    elif ':' in value:
        # if value is an entry point, do usual subclassing

        # Note: the process_type_string stored in the database does *not* end in a dot.
        # In order to avoid that querying for class 'Begin' will also find class 'BeginEnd',
        # we need to search separately for equality and 'like'.
        filters = {
            'or': [
                {'==': value},
                {'like': escape_for_sql_like(get_query_string_from_process_type_string(value))},
            ]
        }
    elif value.startswith('aiida.engine'):
        # For core process types, a filter is not is needed since each process type has a corresponding
        # ormclass type that already specifies everything.
        # Note: This solution is fragile and will break as soon as there is not an exact one-to-one correspondence
        # between process classes and node classes

        # Note: Improve this when issue https://github.com/aiidateam/aiida-core/issues/2475 is addressed
        filters = {'like': '%'}
    else:
        warnings.warn(
            f"Process type '{value}' does not correspond to a registered entry. "
            'This risks queries to fail once the location of the process class changes. '
            f"Add an entry point for '{value}' to remove this warning.",
            AiidaEntryPointWarning,
        )
        filters = {
            'or': [
                {'==': value},
                {'like': escape_for_sql_like(get_query_string_from_process_type_string(value))},
            ]
        }

    return filters


class _QueryTagMap:
    """Cache of tag mappings for a query."""

    def __init__(self):
        """Construct a new instance."""
        self._tag_to_type: dict[str, EntityTypes | None] = {}
        # A dictionary for classes passed to the tag given to them
        # Everything is specified with unique tags, which are strings.
        # But somebody might not care about giving tags, so to do
        # everything with classes one needs a map, that also defines classes
        # as tags, to allow the following example:

        # qb = QueryBuilder()
        # qb.append(PwCalculation, tag='pwcalc')
        # qb.append(StructureData, tag='structure', with_outgoing=PwCalculation)

        # The cls_to_tag_map in this case would be:
        # {PwCalculation: {'pwcalc'}, StructureData: {'structure'}}
        self._cls_to_tag_map: dict[t.Any, set[str]] = {}

    def __repr__(self) -> str:
        return repr(list(self._tag_to_type))

    def __contains__(self, tag: str) -> bool:
        return tag in self._tag_to_type

    def __iter__(self):
        return iter(self._tag_to_type)

    def add(
        self,
        tag: str,
        etype: EntityTypes | None = None,
        klasses: EntityClsType | Sequence[EntityClsType] | None = None,
    ) -> None:
        """Add a tag."""
        self._tag_to_type[tag] = etype
        # if a class was specified allow to get the tag given a class
        if klasses:
            tag_key = tuple(klasses) if isinstance(klasses, (list, set)) else klasses
            self._cls_to_tag_map.setdefault(tag_key, set()).add(tag)

    def remove(self, tag: str) -> None:
        """Remove a tag."""
        self._tag_to_type.pop(tag, None)
        for tags in self._cls_to_tag_map.values():
            tags.discard(tag)

    def get(self, tag_or_cls: str | EntityClsType) -> str:
        """Return the tag or, given a class(es), map to a tag.

        :raises ValueError: if the tag is not found, or the class(es) does not map to a single tag
        """
        if isinstance(tag_or_cls, str):
            if tag_or_cls in self:
                return tag_or_cls
            msg = f'Tag {tag_or_cls!r} is not among my known tags: {list(self)}'
            raise ValueError(msg)
        if self._cls_to_tag_map.get(tag_or_cls, None):
            if len(self._cls_to_tag_map[tag_or_cls]) != 1:
                msg = (
                    f'The object used as a tag ({tag_or_cls}) has multiple values associated with it: '
                    f'{self._cls_to_tag_map[tag_or_cls]}'
                )
                raise ValueError(msg)
            return next(iter(self._cls_to_tag_map[tag_or_cls]))
        msg = f'The given object ({tag_or_cls}) has no tags associated with it.'
        raise ValueError(msg)


def _get_group_type_filter(classifiers: Classifier, subclassing: bool) -> dict:
    """Return filter dictionaries for `Group.type_string` given a set of classifiers.

    :param classifiers: a dictionary with classifiers (note: does *not* support lists)
    :param subclassing: if True, allow for subclasses of the ormclass

    :returns: dictionary in QueryBuilder filter language to pass into {'type_string': ... }
    """
    from aiida.common.escaping import escape_for_sql_like

    value = classifiers.ormclass_type_string[len(GROUP_ENTITY_TYPE_PREFIX) :]

    if not subclassing:
        filters = {'==': value}
    else:
        # This is a hardcoded solution to the problem that the base class `Group` should match all subclasses, however
        # its entry point string is `core` and so will only match those subclasses whose entry point also starts with
        # 'core', however, this is only the case for group subclasses shipped with `aiida-core`. Any plugins from
        # external packages will never be matched. Making the entry point name of `Group` an empty string is also not
        # possible so we perform the switch here in code.
        if value == 'core':
            value = ''
        filters = {'like': f'{escape_for_sql_like(value)}%'}

    return filters
