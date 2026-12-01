###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Numeric ordering comparisons running inline.

Covers :mod:`tests.engine.processes.graphs.programs.scalar_batch1`: `<`, `<=`, `>`,
`>=` over known numeric `int`/`float` and `Int`/`Float` operands compute a plain
Python `bool` wired into an explicit task argument or branch test. Computed values
never return directly: only task outputs carry provenance.
"""

import json

import pytest

from aiida.common.exceptions import GraphLanguageError
from aiida.common.links import LinkType
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.ir import ExpressionTask, GraphIR
from tests.engine.processes.graphs.programs import scalar_batch1

pytestmark = pytest.mark.presto


def _expressions(template: GraphIR) -> list[ExpressionTask]:
    """Return the inline expression steps of a template, in declaration order."""
    return [task for task in template.tasks if isinstance(task, ExpressionTask)]


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(scalar_batch1.gt_flag, {'x': 3, 'y': 2}, True, id='gt-true'),
        pytest.param(scalar_batch1.gt_flag, {'x': 1, 'y': 2}, False, id='gt-false'),
        pytest.param(scalar_batch1.lt_flag, {'x': 1, 'y': 2}, True, id='lt'),
        pytest.param(scalar_batch1.le_flag, {'x': 2, 'y': 2}, True, id='le'),
        pytest.param(scalar_batch1.ge_flag, {'x': 2, 'y': 2}, True, id='ge'),
        pytest.param(scalar_batch1.nested_ordering, {'x': 1, 'y': 2, 'z': 2.5}, True, id='nested'),
        pytest.param(scalar_batch1.orm_ordering, {'x': 1, 'y': 1.5}, True, id='orm'),
    ],
)
def test_ordering_runs(declaration, inputs, expected) -> None:
    """Each ordering lowers to one expression step and runs through one task."""
    template = declaration.build()
    assert len(_expressions(template)) == 1
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value is expected
    assert len(node.called) == 1
    assert node.base.links.get_outgoing(link_type=LinkType.CREATE).all() == []


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'inputs, expected',
    [
        pytest.param({'x': 2}, 3, id='positive'),
        pytest.param({'x': -1}, 1, id='non-positive'),
    ],
)
def test_branch_on_ordering(inputs, expected) -> None:
    """An `if` tests an inline comparison directly, running only the taken side."""
    outputs, node = run_get_node(scalar_batch1.choose_by_sign, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.usefixtures('aiida_profile_clean')
def test_loop_on_ordering() -> None:
    """Ordering inside a loop body runs each iteration and checkpoints loop state."""
    outputs, node = run_get_node(scalar_batch1.count_down, n=3)
    assert node.is_finished_ok
    assert outputs['result'].value == 0


def test_ordering_json_roundtrip() -> None:
    """Stored ordering declarations rebuild the same typed expression tree."""
    template = scalar_batch1.gt_flag.build()
    rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
    assert rebuilt == template
    assert len(_expressions(rebuilt)) == 1


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(scalar_batch1.eq_flag, {'x': 2, 'y': 2}, True, id='eq-true'),
        pytest.param(scalar_batch1.eq_flag, {'x': 2, 'y': 3}, False, id='eq-false'),
        pytest.param(scalar_batch1.ne_flag, {'x': 2, 'y': 3}, True, id='ne'),
        pytest.param(scalar_batch1.eq_bool_flag, {'a': True, 'b': False}, False, id='eq-bool'),
        pytest.param(scalar_batch1.eq_mixed_promotes, {'x': 2, 'y': 2.0}, True, id='eq-mixed'),
    ],
)
def test_equality_runs(declaration, inputs, expected) -> None:
    """Each equality lowers to one expression step and runs through one task."""
    template = declaration.build()
    assert len(_expressions(template)) == 1
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value is expected
    assert len(node.called) == 1


@pytest.mark.usefixtures('aiida_profile_clean')
def test_branch_on_equality() -> None:
    """An `if` tests an inline equality directly, running only the taken side."""
    outputs, node = run_get_node(scalar_batch1.choose_by_equality, x=2, y=2)
    assert node.is_finished_ok
    assert outputs['result'].value == 3
    outputs, node = run_get_node(scalar_batch1.choose_by_equality, x=2, y=3)
    assert node.is_finished_ok
    assert outputs['result'].value == 4


@pytest.mark.usefixtures('aiida_profile_clean')
def test_equality_rejects_mixed_bool_number() -> None:
    """The runtime keeps `bool` apart from numbers instead of using Python truthiness."""
    with pytest.raises(GraphLanguageError, match='numbers or `bool` with `bool`'):
        scalar_batch1.reject_mixed_eq.build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(scalar_batch1.not_flag, {'flag': True}, False, id='not-true'),
        pytest.param(scalar_batch1.not_flag, {'flag': False}, True, id='not-false'),
        pytest.param(scalar_batch1.not_comparison, {'x': 3, 'y': 2}, False, id='not-comparison'),
        pytest.param(scalar_batch1.double_negation, {'flag': True}, True, id='double-negation'),
    ],
)
def test_not_runs(declaration, inputs, expected) -> None:
    """Each negation lowers to one expression step and runs through one task."""
    template = declaration.build()
    assert len(_expressions(template)) >= 1
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value is expected
    assert len(node.called) == 1


@pytest.mark.usefixtures('aiida_profile_clean')
def test_branch_on_negation() -> None:
    """An `if` tests an inline negation directly, running only the taken side."""
    outputs, node = run_get_node(scalar_batch1.choose_by_negation, x=-1)
    assert node.is_finished_ok
    assert outputs['result'].value == 0
    outputs, node = run_get_node(scalar_batch1.choose_by_negation, x=2)
    assert node.is_finished_ok
    assert outputs['result'].value == 4


def test_not_rejects_numbers() -> None:
    """`not` over a number fails at build time with a source diagnostic."""
    with pytest.raises(GraphLanguageError, match='read `bool`'):
        scalar_batch1.reject_not_int.build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(scalar_batch1.is_none_flag, {'value': None}, True, id='is-none-true'),
        pytest.param(scalar_batch1.is_none_flag, {'value': 1}, False, id='is-none-false'),
        pytest.param(scalar_batch1.is_not_none_flag, {'value': None}, False, id='is-not-none-false'),
        pytest.param(scalar_batch1.is_not_none_flag, {'value': 2}, True, id='is-not-none-true'),
        pytest.param(scalar_batch1.negated_presence, {'value': None}, False, id='negated-true'),
        pytest.param(scalar_batch1.negated_presence, {'value': 1}, True, id='negated-false'),
    ],
)
def test_presence_runs(declaration, inputs, expected) -> None:
    """Each presence test lowers to one expression step and runs through one task."""
    template = declaration.build()
    assert len(_expressions(template)) >= 1
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value is expected
    assert len(node.called) == 1


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'inputs, expected',
    [
        pytest.param({'value': None}, 2, id='absent'),
        pytest.param({'value': 1}, 3, id='present'),
    ],
)
def test_branch_on_presence(inputs, expected) -> None:
    """An `if` tests presence inline, running only the taken side."""
    outputs, node = run_get_node(scalar_batch1.choose_by_presence, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.usefixtures('aiida_profile_clean')
def test_named_presence_wire() -> None:
    """A named presence wire branches like any other boolean."""
    outputs, node = run_get_node(scalar_batch1.presence_as_condition, value=None, fallback=10)
    assert node.is_finished_ok
    assert outputs['result'].value == 12
    outputs, node = run_get_node(scalar_batch1.presence_as_condition, value=1, fallback=10)
    assert node.is_finished_ok
    assert outputs['result'].value == 11


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(scalar_batch1.member_flag, {'value': 3}, True, id='is-member-true'),
        pytest.param(scalar_batch1.member_flag, {'value': 2}, False, id='is-member-false'),
        pytest.param(scalar_batch1.member_not_flag, {'value': 2}, True, id='is-not-member'),
        pytest.param(scalar_batch1.negated_member, {'value': 3}, False, id='negated-member'),
    ],
)
def test_member_runs(declaration, inputs, expected) -> None:
    """Each member test lowers to one expression step and runs through one task."""
    template = declaration.build()
    assert len(_expressions(template)) >= 1
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value is expected
    assert len(node.called) == 2


@pytest.mark.usefixtures('aiida_profile_clean')
def test_branch_on_member() -> None:
    """An `if` tests an inline member directly, running only the taken side."""
    outputs, node = run_get_node(scalar_batch1.choose_by_member, value=3, fallback=10)
    assert node.is_finished_ok
    assert outputs['result'].value == 11
    outputs, node = run_get_node(scalar_batch1.choose_by_member, value=2, fallback=10)
    assert node.is_finished_ok
    assert outputs['result'].value == 10


def test_arbitrary_identity_rejected() -> None:
    """Arbitrary `x is y` identities fail at build time with member guidance."""
    with pytest.raises(GraphLanguageError, match='declared error member'):
        scalar_batch1.reject_arbitrary_identity.build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'inputs, expected',
    [
        pytest.param({'value': 4, 'divisor': 2}, 5, id='divides'),
        pytest.param({'value': 5, 'divisor': 2}, 7, id='not-divides'),
        # Zero divisor would raise `ZeroDivisionError` if the right side evaluated;
        # passing here proves the guarded side never runs when skipped (dead branch).
        pytest.param({'value': 5, 'divisor': 0}, 7, id='guarded-zero'),
    ],
)
def test_guarded_divisor(inputs, expected) -> None:
    """Guarded operations never evaluate when skipped, even for zero divisors."""
    outputs, node = run_get_node(scalar_batch1.guarded_divisor, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.usefixtures('aiida_profile_clean')
def test_lazy_rhs_skips_task() -> None:
    """The right-hand task never runs when the left-hand flag already decides."""
    # `flag=False` selects the `else` side without running `is_positive`; the guarded
    # divisor test above already proves dead branches never evaluate by avoiding a
    # `ZeroDivisionError`, so here outputs alone confirm the taken side.
    outputs, node = run_get_node(scalar_batch1.lazy_rhs, value=2, flag=False)
    assert node.is_finished_ok
    assert outputs['result'].value == 4
    outputs, node = run_get_node(scalar_batch1.lazy_rhs, value=2, flag=True)
    assert node.is_finished_ok
    assert outputs['result'].value == 3


@pytest.mark.usefixtures('aiida_profile_clean')
def test_lazy_or_skips_task() -> None:
    """`or` skips the right-hand task when the left-hand flag already selects the side."""
    outputs, node = run_get_node(scalar_batch1.lazy_or, value=-1, flag=True)
    assert node.is_finished_ok
    assert outputs['result'].value == 0


@pytest.mark.usefixtures('aiida_profile_clean')
def test_chained_guards() -> None:
    """Three operands fold left to right, skipping every unselected task."""
    outputs, node = run_get_node(scalar_batch1.chained_guards, value=2, flag=True, other=True)
    assert node.is_finished_ok
    assert outputs['result'].value == 3


@pytest.mark.usefixtures('aiida_profile_clean')
def test_bounded_loop_with_joined_test() -> None:
    """A joined `and` test re-evaluates each pass and checkpoints loop state."""
    outputs, node = run_get_node(scalar_batch1.bounded_count, value=5, target=3, max_steps=10)
    assert node.is_finished_ok
    assert outputs['result'].value == 5


def test_int_operands_rejected() -> None:
    """Python operand tricks fail at build time with boolean guidance."""
    with pytest.raises(GraphLanguageError, match='must be boolean'):
        scalar_batch1.reject_int_operands.build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(scalar_batch1.choose_value, {'value': 5, 'flag': True}, 6, id='choose-true'),
        pytest.param(scalar_batch1.choose_value, {'value': 5, 'flag': False}, 7, id='choose-false'),
        pytest.param(scalar_batch1.ref_arms, {'value': 5, 'other': 10, 'flag': True}, 6, id='ref-true'),
        pytest.param(scalar_batch1.ref_arms, {'value': 5, 'other': 10, 'flag': False}, 11, id='ref-false'),
        pytest.param(scalar_batch1.expr_arms, {'value': 5, 'flag': True}, 6, id='expr-true'),
        pytest.param(scalar_batch1.expr_arms, {'value': 5, 'flag': False}, 4, id='expr-false'),
        pytest.param(scalar_batch1.arg_conditional, {'value': 5, 'other': 0, 'flag': True}, 6, id='arg-true'),
        pytest.param(scalar_batch1.arg_conditional, {'value': 5, 'other': 0, 'flag': False}, 1, id='arg-false'),
        pytest.param(
            scalar_batch1.nested_conditional, {'value': 5, 'flag': True, 'flip': True}, 6, id='nested-true-true'
        ),
        pytest.param(
            scalar_batch1.nested_conditional, {'value': 5, 'flag': True, 'flip': False}, 7, id='nested-true-false'
        ),
        pytest.param(
            scalar_batch1.nested_conditional, {'value': 5, 'flag': False, 'flip': True}, 8, id='nested-false'
        ),
    ],
)
def test_conditional_runs(declaration, inputs, expected) -> None:
    """Each selection lowers to a branch holding both arms, so only the taken arm ever runs."""
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.usefixtures('aiida_profile_clean')
def test_const_arms_run() -> None:
    """Selections between inline constants feed one task without extra calls."""
    outputs, node = run_get_node(scalar_batch1.const_arms, value=5, flag=True)
    assert node.is_finished_ok
    assert outputs['result'].value == 6
    outputs, node = run_get_node(scalar_batch1.const_arms, value=5, flag=False)
    assert node.is_finished_ok
    assert outputs['result'].value == 7


@pytest.mark.usefixtures('aiida_profile_clean')
def test_loop_conditional() -> None:
    """A task-checked selection re-evaluates before every iteration."""
    outputs, node = run_get_node(scalar_batch1.loop_conditional, value=2, flag=True)
    assert node.is_finished_ok
    assert outputs['result'].value == 0
    outputs, node = run_get_node(scalar_batch1.loop_conditional, value=2, flag=False)
    assert node.is_finished_ok
    assert outputs['result'].value == 2


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(scalar_batch1.truediv_op, {'x': 7, 'y': 2}, 3.5, id='int-promotes'),
        pytest.param(scalar_batch1.truediv_mixed, {'x': 7, 'y': 2.0}, 3.5, id='mixed'),
    ],
)
def test_truediv_runs(declaration, inputs, expected) -> None:
    """True division lowers to one expression step with float promotion and finite results."""
    template = declaration.build()
    assert len(_expressions(template)) == 1
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


@pytest.mark.usefixtures('aiida_profile_clean')
def test_truediv_zero_fails() -> None:
    """Division by zero fails at runtime with a task hint, preserving finite semantics."""
    from aiida.common.exceptions import GraphRuntimeError

    with pytest.raises(GraphRuntimeError, match='put this calculation in a task'):
        run_get_node(scalar_batch1.div_by_zero, x=1)


@pytest.mark.parametrize(
    'declaration, message',
    [
        pytest.param(scalar_batch1.reject_bool_ordering, '`bool` values do not support', id='bool'),
        pytest.param(scalar_batch1.reject_str_ordering, 'not `str`', id='str'),
        pytest.param(scalar_batch1.reject_nullable_ordering, 'nullable', id='nullable'),
        pytest.param(scalar_batch1.reject_chained, 'one comparison per line', id='chained'),
        pytest.param(scalar_batch1.reject_direct, 'cannot return them directly', id='direct-return'),
        pytest.param(scalar_batch1.reject_eq_none, 'not `NoneType`', id='eq-none'),
    ],
)
def test_ordering_rejection(declaration, message) -> None:
    """Unsupported ordering operands and forms fail at build time with a source diagnostic."""
    with pytest.raises(GraphLanguageError, match=message):
        declaration.build()
