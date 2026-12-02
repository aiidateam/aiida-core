###########################################################################
# Copyright (c), The AiiDA code. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Build and execution contracts for `:=` assignment expressions in graphs.

Covers binding task outputs, branch and loop tests, call arguments, and inline
operands on their own lines, with reuse afterwards; short-circuit and
conditional bindings stay local to the path that runs, so later statements
cannot read a possibly unbound wire.
"""

import json
import typing as t

import pytest

from aiida.common.exceptions import GraphLanguageError
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.ir import GraphIR, LoopControl
from aiida.engine.processes.graphs.lowering import GraphHandle
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.orm.nodes.process.process import ProcessNode
from tests.engine.processes.graphs.programs import walrus

pytestmark = pytest.mark.presto


def _launch(
    declaration: GraphHandle, inputs: dict[str, t.Any], serialized: bool
) -> tuple[dict[str, t.Any], ProcessNode]:
    """Run a graph declaration directly or from its serialized IR."""
    if serialized:
        spec = GraphIR.from_dict(json.loads(json.dumps(declaration.build().to_dict())))
        return run_get_node(GraphProcess, **GraphProcess._launch_inputs(spec, inputs))
    return run_get_node(declaration, **inputs)


@pytest.mark.parametrize('serialized', [pytest.param(False, id='declaration'), pytest.param(True, id='serialized')])
@pytest.mark.parametrize(
    ('declaration', 'inputs', 'expected'),
    [
        pytest.param(walrus.walrus_call, {'value': 2}, {'result': 5}, id='call-output'),
        pytest.param(walrus.walrus_branch, {'value': 2}, {'result': 13}, id='branch-taken'),
        pytest.param(walrus.walrus_branch, {'value': -1}, {'result': 1}, id='branch-skipped'),
        pytest.param(walrus.walrus_while, {'value': 3}, {'result': 0}, id='loop-counts-down'),
        pytest.param(walrus.walrus_while, {'value': 0}, {'result': 0}, id='loop-skipped'),
        pytest.param(walrus.walrus_argument, {'value': 2}, {'result': 4}, id='call-argument'),
        pytest.param(walrus.walrus_inline, {'value': 2}, {'result': 6}, id='inline-operand'),
        pytest.param(walrus.walrus_short_circuit, {'value': 2, 'flag': True}, {'result': 3}, id='and-taken'),
        pytest.param(walrus.walrus_short_circuit, {'value': 2, 'flag': False}, {'result': 4}, id='and-skipped'),
        pytest.param(walrus.walrus_short_circuit, {'value': -1, 'flag': True}, {'result': 1}, id='and-left-false'),
    ],
)
def test_walrus_executes(
    declaration: GraphHandle, inputs: dict[str, t.Any], expected: dict[str, int], serialized: bool
) -> None:
    """Bound wires read back the values their own line would have bound."""
    outputs, node = _launch(declaration, inputs, serialized)
    assert node.is_finished_ok
    assert {name: value.value for name, value in outputs.items()} == expected


def test_walrus_call_places_before_use() -> None:
    """The hoisted binding places first, keeping task order in source order."""
    assert walrus.walrus_call.build().task_names == ('add', 'add_2')


def test_walrus_branch_test_places_before_arms() -> None:
    """The bound test places before the branch, like an explicit call condition."""
    assert walrus.walrus_branch.build().task_names == ('is_positive', 'branch_2', 'branch_3')


def test_walrus_loop_refreshes_inside_the_body() -> None:
    """The loop starts bound once and rebinds the check every pass."""
    spec = walrus.walrus_while.build()
    assert spec.task_names == ('is_positive', 'loop_2')
    (loop,) = [task for task in spec.tasks if isinstance(task, LoopControl)]
    assert 'is_positive' in loop.body.task_names


def test_walrus_template_round_trips_through_serialization() -> None:
    """Bound names survive the stored-declaration JSON round trip."""
    spec = walrus.walrus_branch.build()
    assert GraphIR.from_dict(json.loads(json.dumps(spec.to_dict()))).to_dict() == spec.to_dict()


@pytest.mark.parametrize(
    ('declaration', 'message'),
    [
        pytest.param(walrus.walrus_rejected_short_circuit, 'skipped side', id='short-circuit-side'),
        pytest.param(walrus.walrus_rejected_conditional_arm, 'conditional arm', id='conditional-arm'),
        pytest.param(walrus.walrus_rejected_element, 'comprehension element', id='comprehension-element'),
        pytest.param(walrus.walrus_rejected_rebind, 'reassigned', id='rebind'),
        pytest.param(walrus.walrus_rejected_unpack, 'unpack', id='unpack'),
        pytest.param(walrus.walrus_rejected_arm_leak, 'not known here', id='arm-leak'),
    ],
)
def test_walrus_rejections_fail_during_build(declaration: GraphHandle, message: str) -> None:
    """Conditional bindings never leak as possibly unbound wires."""
    with pytest.raises(GraphLanguageError, match=message):
        declaration.build()
