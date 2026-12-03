###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Source, wiring, execution, and restart contracts for inline string methods.

Covers :mod:`tests.engine.processes.graphs.programs.inline_strings`: the registered
``str.lower()`` and ``str.startswith(prefix)`` members lower to the shared member-call
expression (no per-method branches in the binder, serializer, or evaluator), reject
unknown members, bad arguments, and non-string or nullable receivers at the source
expression, round-trip through JSON IR with the producer dependency intact, run only
their declared tasks while returning the consuming task's node, and keep a live native
result across a scheduler checkpoint without re-running its producer.
"""

import json

import pytest

from aiida import orm
from aiida.common.exceptions import GraphLanguageError
from aiida.engine import _checkpoint_pickle
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.expressions import MemberCall
from aiida.engine.processes.graphs.ir import GraphIR, InlineExpression
from aiida.engine.processes.graphs.lowering import GraphHandle
from aiida.engine.processes.graphs.run import GraphRun
from aiida.engine.processes.persistence import CheckpointPayload
from tests.engine.processes.graphs.programs import inline_strings

pytestmark = pytest.mark.presto


@pytest.mark.parametrize(
    ('declaration', 'member'),
    [
        pytest.param(inline_strings.check_label, 'lower', id='lower'),
        pytest.param(inline_strings.check_prefix, 'startswith', id='startswith'),
        pytest.param(inline_strings.lower_wire, 'lower', id='lower-wire'),
        pytest.param(inline_strings.startswith_wire, 'startswith', id='startswith-wire'),
    ],
)
def test_registered_string_members_share_the_member_call(declaration: GraphHandle, member: str) -> None:
    """Both string methods lower to one `MemberCall` step and survive a JSON round-trip."""
    template = declaration.build()
    inline = [step for step in template.tasks if isinstance(step, InlineExpression)]
    assert len(inline) == 1
    expression = inline[0].expression
    assert isinstance(expression, MemberCall)
    assert expression.member == member
    assert GraphIR.from_dict(json.loads(json.dumps(template.to_dict()))) == template


def test_startswith_binds_positional_prefix() -> None:
    """The single positional argument binds to the declared `prefix` parameter."""
    template = inline_strings.check_prefix.build()
    [inline] = [step for step in template.tasks if isinstance(step, InlineExpression)]
    assert isinstance(inline.expression, MemberCall)
    assert set(inline.expression.arguments) == {'prefix'}


@pytest.mark.parametrize(
    ('declaration', 'message'),
    [
        pytest.param(inline_strings.dynamic_spec, 'literal format spec', id='dynamic-format'),
        pytest.param(inline_strings.incorrect_spec, 'does not accept this operand', id='format-type'),
        pytest.param(inline_strings.unknown_string_member, 'is not supported', id='unknown-member'),
        pytest.param(inline_strings.lower_with_argument, 'invalid arguments for inline member', id='lower-args'),
        pytest.param(inline_strings.lower_on_int, 'is not supported', id='int-receiver'),
        pytest.param(
            inline_strings.lower_on_nullable, 'require a receiver with a supported builtin type', id='nullable-receiver'
        ),
        pytest.param(
            inline_strings.startswith_missing_prefix, 'invalid arguments for inline member', id='missing-prefix'
        ),
        pytest.param(
            inline_strings.startswith_keyword_prefix, 'invalid arguments for inline member', id='keyword-prefix'
        ),
        pytest.param(
            inline_strings.startswith_wrong_prefix_type,
            r'requires non-nullable `str`',
            id='prefix-arg-type',
        ),
    ],
)
def test_rejected_string_source_fails_during_build(declaration: GraphHandle, message: str) -> None:
    """Unknown members, bad arguments, and non-string receivers fail before execution."""
    with pytest.raises(GraphLanguageError, match=message):
        declaration.build()


def test_check_label_round_trip_keeps_producer_dependency() -> None:
    """The saved IR keeps the `read_label` producer behind the inline step."""
    template = inline_strings.check_label.build()
    assert {'read_label', 'is_ready'} <= set(template.task_names)
    assert any(edge.source == 'read_label' for edge in template.dependencies)
    assert any(edge.target == 'is_ready' for edge in template.dependencies)
    assert GraphIR.from_dict(json.loads(json.dumps(template.to_dict()))).to_dict() == template.to_dict()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'consumer'),
    [
        pytest.param(inline_strings.check_label, 'is_ready', id='lower'),
        pytest.param(inline_strings.check_prefix, 'flag_ready', id='startswith'),
    ],
)
def test_string_execution_launches_only_declared_tasks(declaration: GraphHandle, consumer: str) -> None:
    """The inline step evaluates in the runner: only the two tasks dispatch as children."""
    outputs, node = run_get_node(declaration)
    assert node.is_finished_ok
    assert isinstance(outputs['result'], orm.Bool)
    assert outputs['result'].value is True
    assert len(node.called) == 2
    assert {child.process_label for child in node.called} == {'read_label', consumer}


@pytest.mark.usefixtures('aiida_profile_clean')
def test_graph_returns_consuming_task_node_not_native_string() -> None:
    """The graph output is the node returned by `is_ready`, not the native lowered string."""
    outputs, node = run_get_node(inline_strings.check_label)
    assert node.is_finished_ok
    assert isinstance(outputs['result'], orm.Bool)
    assert outputs['result'].value is True
    assert not isinstance(outputs['result'], orm.Str)


@pytest.mark.parametrize(
    ('declaration', 'given', 'expected', 'consumer', 'inputs'),
    [
        pytest.param(
            inline_strings.formatted_wire,
            {'value': 'Ready'},
            'ready 0.67',
            'echo_text',
            {'text': 'ready 0.67'},
            id='format',
        ),
        pytest.param(
            inline_strings.lower_wire,
            {'value': 'Ready'},
            'ready',
            'is_ready',
            {'label': 'ready'},
            id='lower',
        ),
        pytest.param(
            inline_strings.startswith_wire,
            {'value': 'Ready'},
            True,
            'flag_ready',
            {'flag': True},
            id='startswith',
        ),
    ],
)
def test_inline_string_survives_checkpoint_without_reevaluation(
    declaration: GraphHandle, given: dict, expected: object, consumer: str, inputs: dict
) -> None:
    """A checkpointed native result reaches its consumer without re-running the producer."""
    template = GraphIR.from_dict(declaration.build().to_dict())
    state = GraphRun(template, given=given)
    first = state.step()
    assert state.passed == {'inline': {'result': expected}}
    assert [start.instance for start in first.starts] == [consumer]
    assert first.starts[0].inputs == inputs
    payload = CheckpointPayload({'run': state.to_dict()})
    saved = _checkpoint_pickle.loads_unsafe(_checkpoint_pickle.dumps(payload))['run']
    restored = GraphRun.from_dict(template, state.given, saved)
    assert restored.passed == {'inline': {'result': expected}}
    assert restored.instances == state.instances
    assert restored.step().starts == []
    assert restored.passed == {'inline': {'result': expected}}


@pytest.mark.usefixtures('aiida_profile_clean')
def test_checkpoint_keeps_completed_string_producer() -> None:
    """Restoring a live lowercase result does not dispatch its producer again."""
    template = GraphIR.from_dict(inline_strings.check_label.build().to_dict())
    run = GraphRun(template, given={})
    [producer] = run.step().starts
    assert producer.instance == 'read_label'
    _, node = run_get_node(inline_strings.read_label, **producer.inputs)
    assert node.pk is not None
    run.started(producer.instance, node.pk)
    run.completed(producer.instance, node.pk)
    [consumer] = run.step().starts
    assert consumer.instance == 'is_ready'
    assert consumer.inputs == {'label': 'ready'}

    payload = CheckpointPayload({'run': run.to_dict()})
    saved = _checkpoint_pickle.loads_unsafe(_checkpoint_pickle.dumps(payload))['run']
    restored = GraphRun.from_dict(template, {}, saved)
    assert restored.done == {'read_label': node.pk}
    assert restored.passed == {'inline': {'result': 'ready'}}
    assert restored.step().starts == []
