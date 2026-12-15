###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Execution contracts for short-circuiting boolean expressions.

Covers :mod:`tests.engine.processes.graphs.programs.boolean_expressions`: ``not``,
short-circuit ``and``/``or``, ternaries, and chained ordering comparisons. Each
form runs as ordinary Python between task boundaries, dispatches only its
declared tasks, and returns the consuming task's node. Skipped arms never
evaluate, so a divide by zero hiding behind a short-circuited ``and``, ``or``,
or ternary never fails.
"""

import pytest

from aiida.common.exceptions import GraphLanguageError, GraphTypeCheckError
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.lowering import GraphHandle
from tests.engine.processes.graphs.programs import boolean_expressions, ill_typed

pytestmark = pytest.mark.presto


@pytest.mark.parametrize(
    'declaration',
    [
        pytest.param(boolean_expressions.deferred_and_call, id='and-call'),
        pytest.param(boolean_expressions.deferred_member_receiver, id='member-receiver'),
        pytest.param(boolean_expressions.deferred_or_call, id='or-call'),
        pytest.param(boolean_expressions.deferred_ternary_call, id='ternary-call'),
    ],
)
def test_deferred_task_calls_fail_during_build(declaration: GraphHandle) -> None:
    """A task call in a deferred position fails before execution: tracked calls are top-level assignments."""
    with pytest.raises(GraphLanguageError, match='tracked calls must be top-level assignments'):
        declaration.build()


@pytest.mark.parametrize(
    ('declaration', 'message'),
    [
        pytest.param(ill_typed.ternary_mismatch, 'Argument "value" to "__call__"', id='mismatch'),
        pytest.param(ill_typed.nonbool_and, 'Argument "value" to "__call__"', id='and-int'),
        pytest.param(ill_typed.chained_mismatch, 'Unsupported operand types for <', id='chained-str'),
    ],
)
def test_ill_typed_logic_fails_during_build(isolated_graph, declaration: GraphHandle, message: str) -> None:
    """The type checker rejects ill-typed logic before execution."""
    pytest.importorskip('mypy')
    with pytest.raises(GraphTypeCheckError, match=message):
        isolated_graph(declaration).build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'given', 'expected'),
    [
        pytest.param(boolean_expressions.nonbool_not, {'value': 0}, True, id='not-int'),
        pytest.param(boolean_expressions.nonbool_ternary, {'value': 0, 'first': 1, 'second': 2}, 2, id='ternary-int'),
    ],
)
def test_truthiness_runs_natively(declaration: GraphHandle, given: dict, expected: object) -> None:
    """Non-boolean predicates use Python truthiness inside a block."""
    outputs, node = run_get_node(declaration, **given)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'given', 'expected'),
    [
        pytest.param(
            boolean_expressions.logic_not,
            {'flag': True},
            False,
            id='not-true',
        ),
        pytest.param(
            boolean_expressions.logic_not,
            {'flag': False},
            True,
            id='not-false',
        ),
        pytest.param(
            boolean_expressions.logic_not_comparison,
            {'value': 2},
            False,
            id='not-gt',
        ),
        pytest.param(
            boolean_expressions.logic_not_comparison,
            {'value': -1},
            True,
            id='not-lt',
        ),
        pytest.param(
            boolean_expressions.logic_and,
            {'first': True, 'second': False},
            False,
            id='and',
        ),
        pytest.param(
            boolean_expressions.logic_or,
            {'first': False, 'second': True},
            True,
            id='or',
        ),
        pytest.param(
            boolean_expressions.logic_multi_and,
            {'first': True, 'second': True, 'third': False},
            False,
            id='multi-and',
        ),
        pytest.param(
            boolean_expressions.ternary_int,
            {'flag': True, 'first': 1, 'second': 2},
            1,
            id='ternary-true',
        ),
        pytest.param(
            boolean_expressions.ternary_int,
            {'flag': False, 'first': 1, 'second': 2},
            2,
            id='ternary-false',
        ),
        pytest.param(
            boolean_expressions.ternary_promote,
            {'flag': True, 'first': 1.5, 'second': 2.5},
            1.5,
            id='promote-true',
        ),
        pytest.param(
            boolean_expressions.ternary_promote,
            {'flag': False, 'first': 1.5, 'second': 2.5},
            2.5,
            id='promote-false',
        ),
        pytest.param(
            boolean_expressions.chained_range,
            {'value': 5},
            True,
            id='chained-inside',
        ),
        pytest.param(
            boolean_expressions.chained_range,
            {'value': 50},
            False,
            id='chained-outside',
        ),
        pytest.param(
            boolean_expressions.short_and,
            {'flag': False, 'value': 3},
            False,
            id='short-and-skipped',
        ),
        pytest.param(
            boolean_expressions.short_or,
            {'flag': True, 'value': 3},
            True,
            id='short-or-skipped',
        ),
        pytest.param(
            boolean_expressions.short_ternary,
            {'flag': True, 'value': 3},
            4,
            id='short-ternary-skipped',
        ),
        pytest.param(
            boolean_expressions.branch_on_logic, {'value': 1, 'first': True, 'second': True}, 2, id='branch-taken'
        ),
        pytest.param(
            boolean_expressions.branch_on_logic, {'value': 1, 'first': True, 'second': False}, 3, id='branch-skipped'
        ),
        pytest.param(boolean_expressions.branch_on_not, {'value': 1, 'flag': False}, 2, id='not-taken'),
        pytest.param(boolean_expressions.branch_on_not, {'value': 1, 'flag': True}, 3, id='not-skipped'),
    ],
)
def test_logic_execution_returns_consuming_task_node(declaration: GraphHandle, given: dict, expected: object) -> None:
    """Lazy logic evaluates in the runner: skipped arms never run their failures."""
    outputs, node = run_get_node(declaration, **given)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'given'),
    [
        pytest.param(boolean_expressions.short_and, {'flag': True, 'value': 3}, id='and-taken'),
        pytest.param(boolean_expressions.short_or, {'flag': False, 'value': 3}, id='or-taken'),
        pytest.param(boolean_expressions.short_ternary, {'flag': False, 'value': 3}, id='ternary-taken'),
    ],
)
def test_taken_failures_still_fail_at_runtime(declaration: GraphHandle, given: dict) -> None:
    """A selected arm still reports its own failure instead of silently passing."""
    with pytest.raises(ZeroDivisionError):
        run_get_node(declaration, **given)
