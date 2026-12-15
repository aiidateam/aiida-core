###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Execution and restart contracts for scalar operators in graph bodies.

Covers :mod:`tests.engine.processes.graphs.programs.operator_expressions`: unary
signs, ``+,-,*,//,%,/`` on numerics, ``+`` between strings, ``bool + int``,
powers, bitwise operators, shifts, ordering, equality, and ``is``/``is not``. The
operators run as ordinary Python between task boundaries; only declared tasks
dispatch as children, and a checkpointed value reaches its consumer without
re-running its producer.
"""

import pytest

from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.lowering import GraphHandle
from aiida.orm import Bool, Float, Int
from tests.engine.processes.graphs.programs import operator_expressions

pytestmark = pytest.mark.presto


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'given', 'expected'),
    [
        pytest.param(operator_expressions.bool_bool_add, {'first': True, 'second': True}, (Int, 2), id='bool-bool'),
        pytest.param(operator_expressions.bool_float_add, {'flag': True, 'value': 1.5}, (Float, 2.5), id='bool-float'),
        pytest.param(operator_expressions.bool_subtract, {'flag': True, 'count': 4}, (Int, -3), id='bool-sub'),
        pytest.param(operator_expressions.float_power, {'value': 1.5}, (Float, 2.25), id='float-power'),
        pytest.param(operator_expressions.int_str_compare, {'value': 2}, (Bool, False), id='int-str-eq'),
        pytest.param(operator_expressions.int_bool_compare, {'value': 1, 'flag': True}, (Bool, True), id='int-bool-eq'),
        pytest.param(operator_expressions.chained_compare, {'value': 5}, (Bool, True), id='chained-compare'),
        pytest.param(operator_expressions.boolean_and, {'first': True, 'second': False}, (Bool, False), id='and'),
        pytest.param(operator_expressions.boolean_or, {'first': False, 'second': True}, (Bool, True), id='or'),
        pytest.param(operator_expressions.identity_member, {'value': 1, 'other': 1}, (Bool, True), id='is-value'),
    ],
)
def test_native_operators_run_inside_blocks(
    declaration: GraphHandle, given: dict, expected: tuple[type, object]
) -> None:
    """Operators outside the scalar set run as ordinary Python and feed the consuming task."""
    outputs, node = run_get_node(declaration, **given)
    assert node.is_finished_ok
    node_type, value = expected
    assert type(outputs['result']) is node_type
    assert outputs['result'].value == value
    assert len(node.called) == 1


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'given', 'message'),
    [
        pytest.param(operator_expressions.str_int_add, {'label': 'a'}, 'can only concatenate str', id='str-int'),
        pytest.param(
            operator_expressions.str_subtract, {'first': 'a', 'second': 'b'}, 'unsupported operand type', id='str-sub'
        ),
        pytest.param(operator_expressions.float_bitwise, {'value': 1.5}, 'unsupported operand type', id='float-and'),
        pytest.param(operator_expressions.matrix_multiply, {'value': 2}, 'unsupported operand type', id='matmul'),
    ],
)
def test_invalid_operands_raise_python_type_error(declaration: GraphHandle, given: dict, message: str) -> None:
    """Operand types the checker was told to ignore raise Python's `TypeError` before any task dispatches."""
    with pytest.raises(TypeError, match=message):
        run_get_node(declaration, **given)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'given', 'expected'),
    [
        pytest.param(operator_expressions.unary_signs, {'value': 3}, 0, id='unary'),
        pytest.param(operator_expressions.unary_float, {'value': 2.5}, -2.5, id='unary-float'),
        pytest.param(operator_expressions.add_sub_mul, {'value': 4}, 15, id='add-sub-mul'),
        pytest.param(operator_expressions.floor_mod, {'value': 7}, 3, id='floor-mod'),
        pytest.param(operator_expressions.true_divide, {'value': 7}, 3.5, id='true-divide'),
        pytest.param(operator_expressions.string_concat, {'first': 'Re', 'second': 'ady'}, 'Ready', id='concat'),
        pytest.param(operator_expressions.bool_int_add, {'flag': True, 'count': 4}, 10, id='bool-int'),
        pytest.param(operator_expressions.bitwise_ops, {'value': 5}, 4, id='bitwise'),
        pytest.param(operator_expressions.shift_ops, {'value': 3}, 7, id='shifts'),
        pytest.param(operator_expressions.power_op, {'value': 5}, 25, id='power'),
        pytest.param(operator_expressions.task_operand, {'value': 4}, 8, id='task-operand'),
    ],
)
def test_operator_execution_returns_consuming_task_node(
    declaration: GraphHandle, given: dict, expected: object
) -> None:
    """The runner evaluates operators: only declared tasks dispatch as children."""
    outputs, node = run_get_node(declaration, **given)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    if declaration is operator_expressions.task_operand:
        assert len(node.called) == 2
    elif declaration in (operator_expressions.unary_signs, operator_expressions.add_sub_mul):
        assert len(node.called) == 1
    else:
        assert len(node.called) == 1


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'given', 'expected'),
    [
        pytest.param(
            operator_expressions.numeric_order,
            {'value': 2},
            True,
            id='gt-true',
        ),
        pytest.param(
            operator_expressions.numeric_order,
            {'value': -1},
            False,
            id='gt-false',
        ),
        pytest.param(
            operator_expressions.bool_equality,
            {'first': True, 'second': True},
            True,
            id='bool-eq',
        ),
        pytest.param(
            operator_expressions.string_equality,
            {'first': 'a', 'second': 'b'},
            False,
            id='str-eq',
        ),
        pytest.param(
            operator_expressions.is_none_check,
            {'value': None},
            True,
            id='is-none',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            operator_expressions.is_none_check,
            {'value': 1},
            False,
            id='is-not-none',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            operator_expressions.is_not_none_check,
            {'value': None},
            False,
            id='is-not-false',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(operator_expressions.branch_on_comparison, {'value': 2}, 3, id='branch-true'),
        pytest.param(operator_expressions.branch_on_comparison, {'value': -2}, 0, id='branch-false'),
    ],
)
def test_comparison_execution_returns_consuming_task_node(
    declaration: GraphHandle, given: dict, expected: object
) -> None:
    """The runner evaluates comparisons and guard branches without a predicate task."""
    outputs, node = run_get_node(declaration, **given)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    if declaration is operator_expressions.branch_on_comparison:
        assert len(node.called) == 1
    else:
        assert len(node.called) == 1
        assert isinstance(outputs['result'], (Bool, Int))
