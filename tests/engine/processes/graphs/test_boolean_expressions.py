###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Source, wiring, execution, and restart contracts for short-circuiting boolean expressions.

Covers :mod:`tests.engine.processes.graphs.programs.boolean_expressions`: ``not``,
short-circuit ``and``/``or`` over strict booleans, ternaries over a common
non-nullable scalar type, and chained ordering comparisons. Each form round-trips
through JSON IR, runs only its declared tasks while returning the consuming
task's node, and keeps a live native result across a scheduler checkpoint.
Skipped arms never evaluate, so a divide by zero hiding behind a
short-circuited ``and``, ``or``, or ternary never fails.
"""

import json

import pytest

from aiida.common.exceptions import GraphLanguageError, GraphRuntimeError
from aiida.engine import _checkpoint_pickle
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.expressions import (
    BooleanOperation,
    BooleanOperator,
    ComparisonChain,
    ComparisonOperator,
    Conditional,
    NotOperation,
    dump_expression,
    evaluate_expression,
    load_expression,
)
from aiida.engine.processes.graphs.ir import ExprStep, GraphIR
from aiida.engine.processes.graphs.lowering import GraphHandle
from aiida.engine.processes.graphs.run import GraphRun
from aiida.engine.processes.persistence import CheckpointPayload
from tests.engine.processes.graphs.programs import boolean_expressions

pytestmark = pytest.mark.presto


def _expression_steps(declaration: GraphHandle) -> list[ExprStep]:
    """Return the expression steps of a built template."""
    return [step for step in declaration.build().steps if isinstance(step, ExprStep)]


def test_logic_forms_share_the_binder() -> None:
    """Each lazy spelling lowers through one binder and survives a JSON round-trip."""
    for declaration in (
        boolean_expressions.logic_not,
        boolean_expressions.logic_not_comparison,
        boolean_expressions.logic_and,
        boolean_expressions.logic_or,
        boolean_expressions.logic_multi_and,
        boolean_expressions.ternary_int,
        boolean_expressions.ternary_promote,
        boolean_expressions.chained_range,
        boolean_expressions.short_and,
        boolean_expressions.short_or,
        boolean_expressions.short_ternary,
    ):
        template = declaration.build()
        assert [step for step in template.steps if isinstance(step, ExprStep)]
        assert GraphIR.from_dict(json.loads(json.dumps(template.to_dict()))) == template


def test_not_lowers_to_not_operation() -> None:
    """`not flag` keeps its operand behind an explicit negation node."""
    [step] = _expression_steps(boolean_expressions.logic_not)
    assert isinstance(step.expression, NotOperation)
    assert step.output_type.select('result').types == (bool,)


def test_and_or_lower_to_boolean_operations() -> None:
    """`and` and `or` keep their operator behind an explicit lazy node."""
    [and_step] = _expression_steps(boolean_expressions.logic_and)
    assert isinstance(and_step.expression, BooleanOperation)
    assert and_step.expression.operation is BooleanOperator.AND
    [or_step] = _expression_steps(boolean_expressions.logic_or)
    assert isinstance(or_step.expression, BooleanOperation)
    assert or_step.expression.operation is BooleanOperator.OR


def test_multi_and_nests_left_associatively() -> None:
    """A three-way `and` nests binary conjunctions without extra steps."""
    [step] = _expression_steps(boolean_expressions.logic_multi_and)
    assert isinstance(step.expression, BooleanOperation)
    assert isinstance(step.expression.left, BooleanOperation)


def test_ternary_lowers_to_conditional() -> None:
    """A ternary keeps its condition and both pure arms behind one node."""
    [step] = _expression_steps(boolean_expressions.ternary_int)
    assert isinstance(step.expression, Conditional)
    assert step.output_type.select('result').types == (int,)
    [promoted] = _expression_steps(boolean_expressions.ternary_promote)
    assert isinstance(promoted.expression, Conditional)
    assert promoted.output_type.select('result').types == (float,)


def test_chained_comparison_shares_middle_operand() -> None:
    """The chain saves three operands, not two complete comparisons."""
    [step] = _expression_steps(boolean_expressions.chained_range)
    assert isinstance(step.expression, ComparisonChain)
    assert step.expression.operations == (ComparisonOperator.LT, ComparisonOperator.LT)
    assert len(step.expression.operands) == 3
    assert step.output_type.select('result').types == (bool,)


def test_branch_on_lazy_logic() -> None:
    """Conjunctions and negations guard branches without a task predicate."""
    for declaration in (boolean_expressions.branch_on_logic, boolean_expressions.branch_on_not):
        template = declaration.build()
        assert [step.kind for step in template.steps][-2:] == ['expression', 'branch']
        assert GraphIR.from_dict(json.loads(json.dumps(template.to_dict()))).to_dict() == template.to_dict()


@pytest.mark.parametrize(
    ('declaration', 'message'),
    [
        pytest.param(boolean_expressions.deferred_and_call, 'deferred.*speculatively', id='and-call'),
        pytest.param(boolean_expressions.deferred_member_receiver, 'deferred.*speculatively', id='member-receiver'),
        pytest.param(boolean_expressions.deferred_or_call, 'deferred.*speculatively', id='or-call'),
        pytest.param(boolean_expressions.deferred_ternary_call, 'deferred.*speculatively', id='ternary-call'),
        pytest.param(boolean_expressions.ternary_mismatch, 'common non-nullable scalar', id='mismatch'),
        pytest.param(boolean_expressions.nonbool_and, 'require non-nullable bool', id='and-int'),
        pytest.param(boolean_expressions.nonbool_not, 'require non-nullable bool', id='not-int'),
        pytest.param(boolean_expressions.nonbool_ternary, 'require non-nullable bool', id='ternary-int-cond'),
        pytest.param(boolean_expressions.chained_mismatch, 'ordering comparisons require', id='chained-str'),
    ],
)
def test_rejected_logic_source_fails_during_build(declaration: GraphHandle, message: str) -> None:
    """Strict predicates, common arms, and pure deferred sides fail before execution."""
    with pytest.raises(GraphLanguageError, match=message):
        declaration.build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'given', 'expected'),
    [
        pytest.param(boolean_expressions.logic_not, {'flag': True}, False, id='not-true'),
        pytest.param(boolean_expressions.logic_not, {'flag': False}, True, id='not-false'),
        pytest.param(boolean_expressions.logic_not_comparison, {'value': 2}, False, id='not-gt'),
        pytest.param(boolean_expressions.logic_not_comparison, {'value': -1}, True, id='not-lt'),
        pytest.param(boolean_expressions.logic_and, {'first': True, 'second': False}, False, id='and'),
        pytest.param(boolean_expressions.logic_or, {'first': False, 'second': True}, True, id='or'),
        pytest.param(
            boolean_expressions.logic_multi_and, {'first': True, 'second': True, 'third': False}, False, id='multi-and'
        ),
        pytest.param(boolean_expressions.ternary_int, {'flag': True, 'first': 1, 'second': 2}, 1, id='ternary-true'),
        pytest.param(boolean_expressions.ternary_int, {'flag': False, 'first': 1, 'second': 2}, 2, id='ternary-false'),
        pytest.param(
            boolean_expressions.ternary_promote, {'flag': True, 'first': 1.5, 'second': 2.5}, 1.5, id='promote-true'
        ),
        pytest.param(
            boolean_expressions.ternary_promote, {'flag': False, 'first': 1.5, 'second': 2.5}, 2.5, id='promote-false'
        ),
        pytest.param(boolean_expressions.chained_range, {'value': 5}, True, id='chained-inside'),
        pytest.param(boolean_expressions.chained_range, {'value': 50}, False, id='chained-outside'),
        pytest.param(boolean_expressions.short_and, {'flag': False, 'value': 3}, False, id='short-and-skipped'),
        pytest.param(boolean_expressions.short_or, {'flag': True, 'value': 3}, True, id='short-or-skipped'),
        pytest.param(boolean_expressions.short_ternary, {'flag': True, 'value': 3}, 4, id='short-ternary-skipped'),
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
    with pytest.raises(GraphRuntimeError, match='divide by zero'):
        run_get_node(declaration, **given)


def test_logic_survives_checkpoint_without_reevaluation() -> None:
    """A checkpointed lazy result reaches its consumer without re-running."""
    template = GraphIR.from_dict(boolean_expressions.short_ternary.build().to_dict())
    state = GraphRun(template, given={'flag': True, 'value': 3})
    first = state.step()
    assert state.passed == {template.step('expression').id: {'result': 4}}
    assert [start.call_link_label for start in first.starts] == ['consume_number']
    payload = CheckpointPayload({'run': state.to_dict()})
    saved = _checkpoint_pickle.loads_unsafe(_checkpoint_pickle.dumps(payload))['run']
    restored = GraphRun.from_dict(template, state.given, saved)
    assert restored.passed == state.passed
    assert restored.step().starts == []


def test_lazy_nodes_round_trip_through_dump_and_load() -> None:
    """New expression kinds serialize without resolving any runtime callable."""
    [step] = _expression_steps(boolean_expressions.logic_and)
    assert load_expression(dump_expression(step.expression)) == step.expression
    [ternary] = _expression_steps(boolean_expressions.ternary_int)
    assert load_expression(dump_expression(ternary.expression)) == ternary.expression
    [negated] = _expression_steps(boolean_expressions.logic_not)
    assert load_expression(dump_expression(negated.expression)) == negated.expression


def test_short_circuited_division_never_runs() -> None:
    """Unit-level evaluation skips the dead arm instead of raising."""
    [step] = _expression_steps(boolean_expressions.short_and)
    assert evaluate_expression(step.expression, {'operand_0': False, 'operand_1': 3}) is False
    [or_step] = _expression_steps(boolean_expressions.short_or)
    assert evaluate_expression(or_step.expression, {'operand_0': True, 'operand_1': 3}) is True
