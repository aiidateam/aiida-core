###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Source, wiring, execution, and restart contracts for inline scalar operators.

Covers :mod:`tests.engine.processes.graphs.programs.inline_operators`: eager unary
signs, ``+,-,*,//,%,/`` on finite numerics, ``+`` between strings, ``bool + int``
in either order, integer-only powers, bitwise operators, and shifts, numeric
ordering and equality, boolean and string equality, and ``is``/``is not`` against
``None``. Every form lowers to the shared operator binder (no per-operator
branches in loading or evaluation), round-trips through JSON IR, runs only its
declared tasks while returning the consuming task's node, and keeps a live native
result across a scheduler checkpoint without re-running its producer.
"""

import json

import pytest

from aiida import orm
from aiida.common.exceptions import GraphLanguageError, GraphRuntimeError
from aiida.engine import _checkpoint_pickle
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.expressions import (
    BinaryOperation,
    BinaryOperator,
    Comparison,
    ComparisonOperator,
    Literal,
    UnaryOperation,
    evaluate_expression,
)
from aiida.engine.processes.graphs.ir import GraphIR, InlineExpression
from aiida.engine.processes.graphs.lowering import GraphHandle
from aiida.engine.processes.graphs.run import GraphRun
from aiida.engine.processes.persistence import CheckpointPayload
from tests.engine.processes.graphs.programs import inline_operators

pytestmark = pytest.mark.presto


def _inline_steps(declaration: GraphHandle) -> list[InlineExpression]:
    """Return the inline steps of a built template."""
    return [step for step in declaration.build().tasks if isinstance(step, InlineExpression)]


@pytest.mark.parametrize(
    ('declaration', 'operations'),
    [
        pytest.param(inline_operators.unary_signs, {'neg', 'pos'}, id='unary-signs'),
        pytest.param(inline_operators.add_sub_mul, {'add', 'subtract', 'multiply'}, id='add-sub-mul'),
        pytest.param(inline_operators.floor_mod, {'floor_divide', 'modulo'}, id='floor-mod'),
        pytest.param(inline_operators.true_divide, {'true_divide'}, id='true-divide'),
        pytest.param(inline_operators.bitwise_ops, {'bit_and', 'bit_or', 'bit_xor'}, id='bitwise'),
        pytest.param(inline_operators.shift_ops, {'lshift', 'rshift'}, id='shifts'),
        pytest.param(inline_operators.power_op, {'power'}, id='power'),
    ],
)
def test_arithmetic_operators_share_the_binder(declaration: GraphHandle, operations: set[str]) -> None:
    """Each arithmetic spelling lowers through one binder and survives a JSON round-trip."""
    template = declaration.build()
    inline = [step for step in template.tasks if isinstance(step, InlineExpression)]
    assert inline
    seen = {
        node.operation.value
        for step in inline
        for node in _iter_binary(step.expression)
        if isinstance(node, BinaryOperation)
    } | {
        node.operation.value
        for step in inline
        for node in _iter_unary(step.expression)
        if isinstance(node, UnaryOperation)
    }
    assert operations <= seen
    assert GraphIR.from_dict(json.loads(json.dumps(template.to_dict()))) == template


def _iter_binary(expression: object) -> list[BinaryOperation]:
    """Collect nested binary nodes without re-recognizing operators by name."""
    found: list[BinaryOperation] = []
    stack = [expression]
    while stack:
        node = stack.pop()
        if isinstance(node, BinaryOperation):
            found.append(node)
            stack.extend([node.left, node.right])
        elif isinstance(node, Comparison):
            stack.extend([node.left, node.right])
        elif isinstance(node, UnaryOperation):
            stack.append(node.operand)
    return found


def _iter_unary(expression: object) -> list[UnaryOperation]:
    """Collect nested unary nodes from an inline tree."""
    found: list[UnaryOperation] = []
    stack = [expression]
    while stack:
        node = stack.pop()
        if isinstance(node, UnaryOperation):
            found.append(node)
            stack.append(node.operand)
        elif isinstance(node, BinaryOperation):
            stack.extend([node.left, node.right])
        elif isinstance(node, Comparison):
            stack.extend([node.left, node.right])
    return found


def test_true_divide_always_float() -> None:
    """Integer division through `/` infers a float result."""
    [inline] = _inline_steps(inline_operators.true_divide)
    assert isinstance(inline.expression, BinaryOperation)
    assert inline.expression.operation is BinaryOperator.TRUE_DIVIDE
    assert inline.output_type.select('result').types == (float,)


def test_string_concat_and_bool_int_share_add() -> None:
    """`+` covers strings and `bool + int` without a second addition operator."""
    [string_step] = _inline_steps(inline_operators.string_concat)
    assert isinstance(string_step.expression, BinaryOperation)
    assert string_step.expression.operation is BinaryOperator.ADD
    assert string_step.output_type.select('result').types == (str,)
    inline = _inline_steps(inline_operators.bool_int_add)
    assert len(inline) == 2
    assert all(
        isinstance(step.expression, BinaryOperation) and step.expression.operation is BinaryOperator.ADD
        for step in inline
    )


@pytest.mark.parametrize(
    ('declaration', 'operation'),
    [
        pytest.param(inline_operators.numeric_order, ComparisonOperator.GT, id='gt'),
        pytest.param(inline_operators.float_order, ComparisonOperator.LTE, id='lte'),
        pytest.param(inline_operators.numeric_equality, ComparisonOperator.EQ, id='eq'),
        pytest.param(inline_operators.numeric_inequality, ComparisonOperator.NE, id='ne'),
        pytest.param(inline_operators.is_none_check, ComparisonOperator.IS, id='is'),
        pytest.param(inline_operators.is_not_none_check, ComparisonOperator.IS_NOT, id='is-not'),
    ],
)
def test_comparisons_share_the_binder(declaration: GraphHandle, operation: ComparisonOperator) -> None:
    """Each comparison spelling lowers through one binder and survives a JSON round-trip."""
    template = declaration.build()
    [inline] = [step for step in template.tasks if isinstance(step, InlineExpression)]
    assert isinstance(inline.expression, Comparison)
    assert inline.expression.operation is operation
    assert inline.output_type.select('result').types == (bool,)
    assert GraphIR.from_dict(json.loads(json.dumps(template.to_dict()))) == template


def test_branch_on_inline_comparison() -> None:
    """A numeric comparison can guard a branch without a task predicate."""
    template = inline_operators.branch_on_comparison.build()
    assert [step.kind for step in template.tasks] == ['expression', 'branch']
    assert GraphIR.from_dict(json.loads(json.dumps(template.to_dict()))).to_dict() == template.to_dict()


@pytest.mark.parametrize(
    ('declaration', 'message'),
    [
        pytest.param(inline_operators.bool_bool_add, 'does not support bool with bool', id='bool-bool'),
        pytest.param(inline_operators.bool_float_add, 'only supports bool with int', id='bool-float'),
        pytest.param(inline_operators.bool_subtract, 'requires non-nullable int or float', id='bool-sub'),
        pytest.param(inline_operators.str_int_add, 'requires non-nullable int or float', id='str-int'),
        pytest.param(inline_operators.str_subtract, 'requires non-nullable int or float', id='str-sub'),
        pytest.param(inline_operators.float_power, 'require non-nullable int operands', id='float-power'),
        pytest.param(inline_operators.float_bitwise, 'require non-nullable int operands', id='float-bitwise'),
        pytest.param(inline_operators.int_str_compare, 'two numeric, two bool, or two string', id='int-str-eq'),
        pytest.param(inline_operators.int_bool_compare, 'two numeric, two bool, or two string', id='int-bool-eq'),
        pytest.param(inline_operators.matrix_multiply, 'matrix multiplication has no inline contract', id='matmul'),
        pytest.param(inline_operators.chained_compare, 'chained comparisons', id='chained'),
        pytest.param(inline_operators.boolean_and, 'speculatively run process calls', id='and'),
        pytest.param(inline_operators.boolean_or, 'speculatively run process calls', id='or'),
        pytest.param(inline_operators.identity_member, 'only support `None`', id='is-literal'),
    ],
)
def test_rejected_operator_source_fails_during_build(declaration: GraphHandle, message: str) -> None:
    """Strict operand categories fail before execution with an actionable message."""
    with pytest.raises(GraphLanguageError, match=message):
        declaration.build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'given', 'expected'),
    [
        pytest.param(inline_operators.unary_signs, {'value': 3}, 0, id='unary'),
        pytest.param(inline_operators.unary_float, {'value': 2.5}, -2.5, id='unary-float'),
        pytest.param(inline_operators.add_sub_mul, {'value': 4}, 15, id='add-sub-mul'),
        pytest.param(inline_operators.floor_mod, {'value': 7}, 3, id='floor-mod'),
        pytest.param(inline_operators.true_divide, {'value': 7}, 3.5, id='true-divide'),
        pytest.param(inline_operators.string_concat, {'first': 'Re', 'second': 'ady'}, 'Ready', id='concat'),
        pytest.param(inline_operators.bool_int_add, {'flag': True, 'count': 4}, 10, id='bool-int'),
        pytest.param(inline_operators.bitwise_ops, {'value': 5}, 4, id='bitwise'),
        pytest.param(inline_operators.shift_ops, {'value': 3}, 7, id='shifts'),
        pytest.param(inline_operators.power_op, {'value': 5}, 25, id='power'),
        pytest.param(inline_operators.task_operand, {'value': 4}, 8, id='task-operand'),
    ],
)
def test_operator_execution_returns_consuming_task_node(
    declaration: GraphHandle, given: dict, expected: object
) -> None:
    """Inline operators evaluate in the runner: only declared tasks dispatch as children."""
    outputs, node = run_get_node(declaration, **given)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    if declaration is inline_operators.task_operand:
        assert len(node.called) == 2
    elif declaration in (inline_operators.unary_signs, inline_operators.add_sub_mul):
        assert len(node.called) == 1
    else:
        assert len(node.called) == 1


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'given', 'expected'),
    [
        pytest.param(inline_operators.numeric_order, {'value': 2}, True, id='gt-true'),
        pytest.param(inline_operators.numeric_order, {'value': -1}, False, id='gt-false'),
        pytest.param(inline_operators.bool_equality, {'first': True, 'second': True}, True, id='bool-eq'),
        pytest.param(inline_operators.string_equality, {'first': 'a', 'second': 'b'}, False, id='str-eq'),
        pytest.param(inline_operators.is_none_check, {'value': None}, True, id='is-none'),
        pytest.param(inline_operators.is_none_check, {'value': 1}, False, id='is-not-none'),
        pytest.param(inline_operators.is_not_none_check, {'value': None}, False, id='is-not-false'),
        pytest.param(inline_operators.branch_on_comparison, {'value': 2}, 3, id='branch-true'),
        pytest.param(inline_operators.branch_on_comparison, {'value': -2}, 0, id='branch-false'),
    ],
)
def test_comparison_execution_returns_consuming_task_node(
    declaration: GraphHandle, given: dict, expected: object
) -> None:
    """Inline comparisons evaluate in the runner and guard branches without a predicate task."""
    outputs, node = run_get_node(declaration, **given)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    if declaration is inline_operators.branch_on_comparison:
        assert len(node.called) == 1
    else:
        assert len(node.called) == 1
        assert isinstance(outputs['result'], (orm.Bool, orm.Int))


def test_operator_survives_checkpoint_without_reevaluation() -> None:
    """A checkpointed native result reaches its consumer without re-running."""
    template = GraphIR.from_dict(inline_operators.add_wire.build().to_dict())
    state = GraphRun(template, given={'value': 4})
    first = state.step()
    assert state.passed == {'inline': {'result': 5}}
    assert [start.instance for start in first.starts] == ['add']
    assert first.starts[0].inputs == {'x': 5, 'y': 2}
    payload = CheckpointPayload({'run': state.to_dict()})
    saved = _checkpoint_pickle.loads_unsafe(_checkpoint_pickle.dumps(payload))['run']
    restored = GraphRun.from_dict(template, state.given, saved)
    assert restored.passed == {'inline': {'result': 5}}
    assert restored.instances == state.instances
    assert restored.step().starts == []


@pytest.mark.parametrize(
    ('expression', 'message'),
    [
        pytest.param(
            BinaryOperation(
                operation=BinaryOperator.TRUE_DIVIDE,
                left=Literal(value=1),
                right=Literal(value=0),
            ),
            'divide by zero',
            id='divide-by-zero',
        ),
        pytest.param(
            BinaryOperation(
                operation=BinaryOperator.MODULO,
                left=Literal(value=1),
                right=Literal(value=0),
            ),
            'divide by zero',
            id='modulo-by-zero',
        ),
    ],
)
def test_zero_division_fails_at_runtime(expression: BinaryOperation, message: str) -> None:
    """Zero divisors fail as runtime errors, not build-time rejections."""
    with pytest.raises(GraphRuntimeError, match=message):
        evaluate_expression(expression, {})


def test_nonfinite_float_result_fails_at_runtime() -> None:
    """A finite input can still overflow to a nonfinite float during evaluation."""
    expression = BinaryOperation(
        operation=BinaryOperator.TRUE_DIVIDE, left=Literal(value=1e308), right=Literal(value=1e-308)
    )
    with pytest.raises(GraphRuntimeError, match='nonfinite'):
        evaluate_expression(expression, {})


def test_power_and_shift_bounds_fail_at_runtime() -> None:
    """Negative and oversize exponents and shifts fail with their documented bounds."""
    negative = BinaryOperation(operation=BinaryOperator.POWER, left=Literal(value=2), right=Literal(value=-1))
    with pytest.raises(GraphRuntimeError, match='negative exponent'):
        evaluate_expression(negative, {})
    oversize = BinaryOperation(operation=BinaryOperator.POWER, left=Literal(value=2), right=Literal(value=2000))
    with pytest.raises(GraphRuntimeError, match='supported bound 1024'):
        evaluate_expression(oversize, {})
    shift = BinaryOperation(operation=BinaryOperator.LSHIFT, left=Literal(value=1), right=Literal(value=-1))
    with pytest.raises(GraphRuntimeError, match='negative amount'):
        evaluate_expression(shift, {})
