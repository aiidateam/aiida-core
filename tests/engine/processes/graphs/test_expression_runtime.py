###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Execution contracts for Python expressions around task calls.

Covers :mod:`tests.engine.processes.graphs.programs.expressions`: arithmetic and
member calls run as ordinary Python, nested task calls dispatch once each in
Python evaluation order, and a failing operand stops the graph before any later
task starts.
"""

import pytest

from aiida import orm
from aiida.common.exceptions import GraphError, GraphTypeCheckError
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.lowering import GraphHandle
from aiida.orm import QueryBuilder, TaskNode
from tests.engine.processes.graphs.programs import expressions, ill_typed

pytestmark = pytest.mark.presto


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'given', 'expected', 'processes'),
    [
        pytest.param(
            expressions.arithmetic_expression,
            {'value': 4},
            7,
            1,
            id='arithmetic',
        ),
        pytest.param(
            expressions.mixed_expression,
            {'value': 4},
            20,
            3,
            id='mixed',
        ),
        pytest.param(
            expressions.generic_expression,
            {'value': 4},
            9,
            2,
            id='generic',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            expressions.member_expression,
            {'value': 5},
            4,
            2,
            id='members',
        ),
        pytest.param(expressions.unsupported_member, {'value': 5}, 5, 1, id='dunder-member'),
        pytest.param(
            expressions.ordered_operand,
            {'value': 6, 'divisor': 2},
            10,
            2,
            id='ordered-operand',
        ),
        pytest.param(
            expressions.ordered_argument,
            {'value': 6, 'divisor': 2},
            10,
            2,
            id='ordered-argument',
        ),
        pytest.param(
            expressions.two_dispatch_boundaries,
            {'value': 6, 'divisor': 2},
            80,
            3,
            id='two-boundaries',
        ),
        pytest.param(
            expressions.waiting_operand,
            {'value': 6, 'divisor': 2},
            10,
            3,
            id='waiting-operand',
        ),
        pytest.param(
            expressions.ordered_conditional,
            {'value': 6, 'divisor': 0, 'flag': False},
            7,
            2,
            id='skipped-operand',
        ),
        pytest.param(
            expressions.independent_nested_calls,
            {'value': 6},
            15,
            3,
            id='independent-calls',
        ),
        pytest.param(
            expressions.expression_name_collision,
            {'value': 2},
            5,
            2,
            id='name-collision',
        ),
    ],
)
def test_expressions_around_task_calls_run(
    declaration: GraphHandle, given: dict, expected: int, processes: int
) -> None:
    """Expressions run natively; each nested task call dispatches once."""
    outputs, node = run_get_node(declaration, **given)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == processes


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'expected'),
    [
        pytest.param(expressions.integer_properties, 12, id='properties'),
        pytest.param(expressions.integer_from_bytes, 7, id='from-bytes'),
    ],
)
def test_integer_members_accept_node_inputs(declaration: GraphHandle, expected: int) -> None:
    """Property reads and class calls run on the value of an `Int` node input."""
    outputs, node = run_get_node(declaration, value=orm.Int(5))
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'given', 'error'),
    [
        pytest.param(
            expressions.encode_integer,
            {'value': 65536},
            OverflowError,
            id='to-bytes-overflow',
        ),
        pytest.param(
            expressions.reversed_keywords,
            {'value': 1, 'zero': 0, 'values': [9]},
            ZeroDivisionError,
            id='keyword',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
    ],
)
def test_value_dependent_member_failure_raises_natively(
    declaration: GraphHandle, given: dict, error: type[Exception]
) -> None:
    """A member call that fails for the given value raises Python's own error."""
    with pytest.raises(error):
        run_get_node(declaration, **given)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('declaration', [expressions.ordered_operand, expressions.ordered_argument])
def test_failing_operand_precedes_nested_task(declaration: GraphHandle) -> None:
    """An operand evaluated before a nested call stops the graph before the call dispatches."""
    with pytest.raises(ZeroDivisionError):
        run_get_node(declaration, value=6, divisor=0)
    assert QueryBuilder().append(TaskNode).count() == 0


def test_plain_output_is_rejected() -> None:
    """A computed Python value is not a provenance node the graph can return."""
    with pytest.raises(GraphError, match='task'):
        expressions.plain_output.build()


@pytest.mark.parametrize(
    ('declaration', 'message'),
    [
        pytest.param(ill_typed.invalid_member_arguments, 'Too many arguments for "bit_count"', id='member-args'),
        pytest.param(ill_typed.invalid_member_argument_type, 'Argument 1 to "to_bytes"', id='member-arg-type'),
        pytest.param(ill_typed.invalid_property_receiver, '"str" has no attribute "real"', id='property-receiver'),
        pytest.param(ill_typed.invalid_class_member, 'Missing positional argument "self"', id='class-member'),
        pytest.param(ill_typed.invalid_from_bytes_argument, 'Argument 1 to "from_bytes"', id='from-bytes-arg'),
        pytest.param(ill_typed.expression_result_attribute, '"int" has no attribute "result"', id='result-attr'),
        pytest.param(ill_typed.invalid_operand, r'Unsupported operand types for \+', id='operand-type'),
        pytest.param(ill_typed.fstring_argument, 'Argument "y" to "__call__"', id='fstring-argument'),
        pytest.param(ill_typed.nonfinite_literal, 'Argument "x" to "__call__"', id='float-literal'),
    ],
)
def test_ill_typed_expressions_fail_during_build(isolated_graph, declaration: GraphHandle, message: str) -> None:
    """The type checker rejects invalid members, receivers, and operands before execution."""
    pytest.importorskip('mypy')
    with pytest.raises(GraphTypeCheckError, match=message):
        isolated_graph(declaration).build()
