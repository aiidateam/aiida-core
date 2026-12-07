###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""ORM node for a function-backed task."""

import typing as t

from aiida.common.lang import classproperty, override
from aiida.common.links import LinkType
from aiida.orm.nodes.process.calculation.calculation import CalculationNode
from aiida.orm.nodes.process.process import ProcessNodeLinks
from aiida.orm.utils.managers import NodeLinksManager
from aiida.orm.utils.mixins import FunctionCalculationMixin

if t.TYPE_CHECKING:
    from aiida.orm import Node

__all__ = ('TaskNode',)


class TaskNodeLinks(ProcessNodeLinks):
    """Link constraints for function-backed tasks."""

    @override
    def validate_outgoing(self, target: 'Node', link_type: LinkType, link_label: str) -> None:
        """A task may create a new node or return a stored node."""
        super().validate_outgoing(target, link_type, link_label)
        if link_type is LinkType.CREATE and target.is_stored:
            msg = 'Task CREATE links require an unstored target node.'
            raise ValueError(msg)
        if link_type is LinkType.RETURN and not target.is_stored:
            msg = 'Task RETURN links require a stored target node.'
            raise ValueError(msg)


class TaskNode(FunctionCalculationMixin, CalculationNode):
    """Record the execution of a function-backed task."""

    CHECKPOINT_OUTPUT_DIGEST = 'checkpoint_output_digest'

    _CLS_NODE_LINKS = TaskNodeLinks

    @classproperty
    def _updatable_attributes(cls) -> tuple[str, ...]:  # noqa: N805
        return super()._updatable_attributes + (cls.CHECKPOINT_OUTPUT_DIGEST,)

    @property
    @override
    def inputs(self) -> NodeLinksManager:
        """Return the task's input ports, excluding implicit container member dependencies."""
        return NodeLinksManager(node=self, link_type=LinkType.INPUT, incoming=True)

    @property
    @override
    def outputs(self) -> NodeLinksManager:
        """Return the task's created and returned output ports."""
        return NodeLinksManager(node=self, link_type=(LinkType.CREATE, LinkType.RETURN), incoming=False)
