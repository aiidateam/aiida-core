###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Launchable graph handles and declaration markers; source lowering was retired.

Block-only scheduling compiles ordinary Python between explicit task
boundaries (see :mod:`aiida.engine.processes.graphs.python_blocks`). This
module retains the shared handle base for stored graphs, the `dataflow` and
`Forward` declaration markers, and the launch-input envelope. The restricted
expression compiler that used to lower `@graph` bodies is removed; its tests
remain on the prior branch for comparison.
"""

from __future__ import annotations

import functools
import inspect
import typing as t
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager

from aiida.common.exceptions import GraphError, GraphLanguageError, GraphValidationError, InvalidOperation
from aiida.engine.processes.graphs.ir import GraphIR
from aiida.engine.processes.graphs.port_declarations import Forward
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.engine.processes.graphs.runtime_config import copy_config
from aiida.engine.processes.graphs.tasks import _function_identifier
from aiida.engine.processes.graphs.validate import validate_process_boundary

__all__ = ('Forward', 'GraphHandle', 'dataflow')

P = t.ParamSpec('P')
R = t.TypeVar('R')


class GraphHandle(t.Generic[P, R]):
    """A launchable graph backed by a stored definition.

    Source-backed handles are constructed by the block compiler, which owns
    validation and template caching. A plain source-backed handle built
    directly cannot compile: declare graphs with `@graph` instead.
    """

    def __init__(self, function: Callable[P, R] | GraphIR, *, defaults: Mapping[str, t.Any] | None = None) -> None:
        self._source = function
        self._defaults = copy_config(defaults) if defaults is not None else {}
        self._template: GraphIR | None = None
        if isinstance(function, GraphIR):
            validate_process_boundary(function)
            self._identifier = function.identifier or '<stored graph>'
            self._template = function
        else:
            self._identifier = _function_identifier(function)
            # Copy name and docstring, not the function state: the handle owns its identifier.
            functools.update_wrapper(self, function, updated=())

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R:
        msg = f'`{self.identifier}` declares a graph; launch it with `run` or `submit`.'
        raise GraphError(msg)

    @property
    def identifier(self) -> str:
        """Return the fully qualified name of the graph declaration."""
        return self._identifier

    @property
    def function(self) -> Callable[..., t.Any]:
        """Return the declared function for the block compiler.

        :raises InvalidOperation: if the handle was restored without a source declaration.
        """
        if isinstance(self._source, GraphIR):
            msg = 'a restart handle has no source declaration; use it to launch the stored graph.'
            raise InvalidOperation(msg)
        return self._source

    def build(self) -> GraphHandle[P, R]:
        """Return this handle after ensuring its stored template exists.

        The compiled template stays private; no public API returns `GraphIR`.

        :raises GraphLanguageError: if the handle holds a source declaration, which only
            the block compiler can build.
        """
        if self._template is None:
            msg = (
                f'`{self.identifier}` holds a source declaration; source compilation was retired, '
                'declare graphs with `@graph` instead of constructing handles directly.'
            )
            raise GraphLanguageError(msg)
        return self

    def _require_template(self) -> GraphIR:
        """Return the privately cached template, insisting a build ran first."""
        template = self.build()._template
        assert template is not None
        return template

    @property
    def process_class(self) -> type[GraphProcess]:
        """Return the process class executing graphs."""
        return GraphProcess

    def get_launch_inputs(self, **inputs: t.Any) -> dict[str, t.Any]:
        """Validate graph arguments and prepare the declaration and provenance inputs.

        Bind source-backed graphs by their function signature and stored graphs by their input ports.
        Execution inputs ride under `runtime_config`; standard `metadata` passes through.
        """
        inputs = {**copy_config(self._defaults), **inputs}
        runtime_config = inputs.pop('runtime_config', {})
        if not isinstance(runtime_config, Mapping):
            msg = '`runtime_config` must be a mapping keyed by placement path.'
            raise GraphValidationError(msg)
        metadata = inputs.pop('metadata', None)
        if isinstance(metadata, Mapping) and any(
            key != 'options' and isinstance(value, Mapping) and 'options' in value for key, value in metadata.items()
        ):
            msg = (
                'per-placement execution inputs ride under `runtime_config`, keyed by placement name; '
                'standard keys (label, `store_provenance`, ...) go directly under `metadata`'
            )
            raise GraphValidationError(msg)
        if not isinstance(self._source, GraphIR):
            # Positional-only parameters accept keywords at launch. Keep keyword-only parameters in place
            # so a required keyword-only parameter can still follow a positional parameter with a default.
            parameters = [
                parameter.replace(kind=inspect.Parameter.POSITIONAL_OR_KEYWORD)
                if parameter.kind is inspect.Parameter.POSITIONAL_ONLY
                else parameter
                for parameter in inspect.signature(self._source).parameters.values()
            ]
            inputs = dict(inspect.Signature(parameters).bind_partial(**inputs).arguments)
        launch_inputs = GraphProcess._launch_inputs(self._require_template(), inputs, runtime_config=runtime_config)
        if metadata is not None:
            launch_inputs['metadata'] = metadata
        return launch_inputs


def dataflow() -> AbstractContextManager[None]:
    """Declare call sites that may run concurrently inside a graph body.

    Steps inside the block are ordered by their data dependencies; steps before
    and after the block wait for the entire block. Python blocks that may touch
    shared state (module-level names other than side-effect-free builtins,
    imports, or `list`/`dict` live values) keep source order among themselves.

    The block is lexical within one graph body: branch arms and loop bodies
    inside it, at any nesting depth, belong to the block. Loop iterations stay
    sequential through their carried state. The body of a called graph
    declares its own `dataflow()` blocks. Compilation rejects a block opened
    inside another block of the same graph body.

    :raises GraphLanguageError: if called outside a compiled graph body.
    """
    msg = '`dataflow` is a graph declaration; use `with dataflow():` inside a `@graph` body.'
    raise GraphLanguageError(msg)
