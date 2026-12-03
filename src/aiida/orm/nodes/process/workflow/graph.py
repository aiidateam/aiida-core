###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Module with `Node` sub class for the execution of a graph of tasks."""

from aiida.common.lang import override
from aiida.common.links import LinkType
from aiida.orm.nodes.process.workflow.workflow import WorkflowNode
from aiida.orm.utils.managers import NodeLinksManager

__all__ = ('GraphNode',)


class GraphNode(WorkflowNode):
    """ORM class for all nodes representing the execution of a graph of tasks.

    Graphs share one process class with the executed graph carried in inputs, so the node records which workflow
    ran where `process_type` alone cannot.
    """

    GRAPH_DEFINITION_KEY = 'graph_definition'
    EXECUTOR_UUID_KEY = 'graph_executor_uuid'
    CHECKPOINT_OUTPUT_DIGEST = 'checkpoint_output_digest'
    _updatable_attributes = (
        *WorkflowNode._updatable_attributes,
        GRAPH_DEFINITION_KEY,
        EXECUTOR_UUID_KEY,
        CHECKPOINT_OUTPUT_DIGEST,
    )
    @property
    @override
    def inputs(self) -> NodeLinksManager:
        """Return the graph's input ports."""
        return NodeLinksManager(node=self, link_type=LinkType.INPUT, incoming=True)
