###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Inline arithmetic evaluated without child processes.

Covers :mod:`tests.engine.processes.graphs.programs.inline_expressions`: unary `+`/`-`
and binary `+`, `-`, `*`, `//`, `%` over known numeric `int`/`float` and `Int`/`Float`
operands promote like Python with finite results. Computed values wire into explicit
task arguments through the literal serialization path; graphs never return them directly.
"""

import json

import pytest

from aiida.common.exceptions import GraphLanguageError, GraphRuntimeError, GraphTypeCheckError
from aiida.common.links import LinkType
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.ir import ExpressionTask, GraphIR
from tests.engine.processes.graphs.programs import inline_expressions

pytestmark = pytest.mark.presto


def _expressions(template: GraphIR) -> list[ExpressionTask]:
    """Return the inline expression steps of a template, in declaration order."""
    return [task for task in template.tasks if isinstance(task, ExpressionTask)]


@pytest.mark.usefixtures('aiida_profile_clean')
def test_scaled_sum_runs_inline() -> None:
    """One consuming task runs; both inline operations evaluate without dispatch."""
    outputs, node = run_get_node(inline_expressions.scaled_sum, x=2, y=3)
    assert node.is_finished_ok
    assert outputs['result'].value == 9
    assert len(node.called) == 1
    assert all(child.is_finished_ok for child in node.called)
    assert node.base.links.get_outgoing(link_type=LinkType.CREATE).all() == []


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(inline_expressions.add_op, {'x': 2, 'y': 3}, 5, id='add'),
        pytest.param(inline_expressions.sub_op, {'x': 2, 'y': 3}, -1, id='sub'),
        pytest.param(inline_expressions.mul_op, {'x': 2, 'y': 3}, 6, id='mul'),
        pytest.param(inline_expressions.floordiv_op, {'x': 7, 'y': 2}, 3, id='floordiv'),
        pytest.param(inline_expressions.mod_op, {'x': 7, 'y': 2}, 1, id='mod'),
        pytest.param(inline_expressions.neg_op, {'x': 2}, -2, id='neg'),
        pytest.param(inline_expressions.pos_op, {'x': 2}, 2, id='pos'),
    ],
)
def test_operators_run(declaration, inputs, expected) -> None:
    """Each operator lowers to one expression step and runs through one task."""
    template = declaration.build()
    assert len(_expressions(template)) == 1
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(inline_expressions.nested_mixed, {'x': 2, 'y': 3, 'z': 1.5}, 7.5, id='nested-promotes'),
        pytest.param(inline_expressions.orm_mixed, {'x': 2, 'y': 1.5}, 3.5, id='orm-promotes'),
    ],
)
def test_nesting_and_mixed_types_run(declaration, inputs, expected) -> None:
    """Nesting evaluates in one step; mixed `int`/`float` and `Int`/`Float` promote to `float`."""
    template = declaration.build()
    assert len(_expressions(template)) == 1
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


@pytest.mark.parametrize(
    'declaration, message',
    [
        pytest.param(inline_expressions.reject_bool, '`bool` values do not support', id='bool'),
        pytest.param(inline_expressions.reject_str, 'concatenates `str` with `str` only', id='str'),
        pytest.param(inline_expressions.reject_nullable, 'nullable', id='nullable'),
        pytest.param(inline_expressions.reject_unknown, 'known `int`, `float`, or `bool`', id='unknown'),
        pytest.param(inline_expressions.reject_mixed_types, 'concatenates `str` with `str` only', id='incompatible'),
        pytest.param(inline_expressions.reject_div, 'cannot feed', id='div'),
        pytest.param(inline_expressions.reject_pow, 'powers', id='pow'),
        pytest.param(inline_expressions.reject_nested_call, 'on its own line first', id='nested-call'),
        pytest.param(inline_expressions.reject_direct, 'cannot return them directly', id='direct-return'),
        pytest.param(inline_expressions.reject_passthrough, 'cannot return them directly', id='passthrough-return'),
    ],
)
def test_static_rejection(declaration, message) -> None:
    """Unsupported operators and operands fail at build time with a source diagnostic."""
    with pytest.raises((GraphLanguageError, GraphTypeCheckError), match=message):
        declaration.build()


def test_inline_result_cannot_cross_graph_boundary() -> None:
    """Subgraphs cannot store an inline expression as their own input."""
    with pytest.raises(GraphTypeCheckError, match='cannot cross into graph step'):
        inline_expressions.reject_subgraph_input.build()


def test_arithmetic_json_roundtrip() -> None:
    """Stored arithmetic declarations rebuild the same typed expression tree."""
    template = inline_expressions.scaled_sum.build()
    rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
    assert rebuilt == template
    assert len(_expressions(rebuilt)) == 1


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected, steps',
    [
        pytest.param(inline_expressions.mapped_sum, {'values': [1, 2, 3]}, 12, 1, id='map'),
        pytest.param(inline_expressions.mapped_sum, {'values': []}, 0, 1, id='map-empty'),
        pytest.param(inline_expressions.chained_map, {'values': [1, 2]}, 10, 2, id='chained'),
        pytest.param(
            inline_expressions.shadowed_map, {'values': [1, 2], 'value': 100, 'scale': 10}, 30, 1, id='shadowed'
        ),
    ],
)
def test_comprehension_runs(declaration, inputs, expected, steps) -> None:
    """Each map lowers to expression steps and runs through one task."""
    template = declaration.build()
    assert len(_expressions(template)) == steps
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


@pytest.mark.usefixtures('aiida_profile_clean')
def test_comprehension_rejects_value_outside_element_type() -> None:
    """The runtime checks the list element contract even when the port accepts the container."""
    with pytest.raises(GraphRuntimeError, match='inline comprehension item 1 must be a finite `int`'):
        run_get_node(inline_expressions.mapped_sum, values=[1, 2.5])


@pytest.mark.parametrize(
    'declaration, message',
    [
        pytest.param(inline_expressions.reject_filter, 'compare the bound element', id='filter'),
        pytest.param(inline_expressions.reject_nested, 'only one `for` clause', id='nested'),
        pytest.param(inline_expressions.reject_tuple_target, 'simple name', id='tuple-target'),
        pytest.param(inline_expressions.reject_call_source, 'on its own line', id='call-source'),
        pytest.param(inline_expressions.reject_bare_list, 'statically typed', id='bare-list'),
        pytest.param(inline_expressions.reject_direct_map, 'cannot return them directly', id='direct-return'),
    ],
)
def test_comprehension_rejection(declaration, message) -> None:
    """Unsupported comprehension forms fail at build time with a source diagnostic."""
    with pytest.raises(GraphLanguageError, match=message):
        declaration.build()
