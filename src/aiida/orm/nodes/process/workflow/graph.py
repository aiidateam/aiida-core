###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Module with `Node` sub class for the execution of a graph of tasks."""

import typing as t

from aiida.common.lang import override
from aiida.common.links import LinkType
from aiida.orm.nodes.process.workflow.workflow import WorkflowNode
from aiida.orm.utils.managers import NodeLinksManager

if t.TYPE_CHECKING:
    from aiida.engine.processes.graphs import GraphHandle

__all__ = ('GraphNode',)


class GraphNode(WorkflowNode):
    """ORM class for all nodes representing the execution of a graph of tasks.

    Graphs share one process class with the executed graph carried in inputs, so the node records which workflow
    ran where `process_type` alone cannot.
    """

    RUNTIME_CONFIG_KEY = 'graph_runtime_config_v1'

    @property
    @override
    def inputs(self) -> NodeLinksManager:
        """Return the graph's input ports."""
        return NodeLinksManager(node=self, link_type=LinkType.INPUT, incoming=True)

    def get_graph_handle(self) -> 'GraphHandle[..., object]':
        """Return a handle that launches a new run of the stored graph.

        :return: A launchable graph with the recorded inputs, metadata and runtime configuration as defaults.
        """
        from aiida.engine.processes.graphs import GraphHandle
        from aiida.engine.processes.graphs.ir import GraphIR
        from aiida.orm.utils.serialize import deserialize_data

        inputs = self.base.links.get_incoming(link_type=LinkType.INPUT, include_container_members=False).nested()
        graph = GraphIR.from_dict(inputs['graph'].get_dict())
        defaults = {**inputs.get('graph_inputs', {}), **(self.get_metadata_inputs() or {})}
        if self.RUNTIME_CONFIG_KEY in self.base.attributes:
            defaults['runtime_config'] = deserialize_data(self.base.attributes.get(self.RUNTIME_CONFIG_KEY))
        return GraphHandle(graph, defaults=defaults)

    @override
    def get_builder_restart(self):
        """Return a builder prepopulated with the launch envelope, including runtime config."""
        from aiida.orm.utils.serialize import deserialize_data

        builder = super().get_builder_restart()
        if self.RUNTIME_CONFIG_KEY in self.base.attributes:
            builder['runtime_config'] = deserialize_data(self.base.attributes.get(self.RUNTIME_CONFIG_KEY))
        return builder
