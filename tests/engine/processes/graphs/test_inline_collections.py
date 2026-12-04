###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Build, execute, and resume typed inline collection operations."""

import json

import pytest

from aiida import orm
from aiida.common.exceptions import GraphLanguageError, GraphRuntimeError, GraphTypeCheckError, GraphValidationError
from aiida.engine import _checkpoint_pickle, run_get_node
from aiida.engine.processes.graphs.expressions import MemberCall
from aiida.engine.processes.graphs.ir import ExprStep, GraphIR
from aiida.engine.processes.graphs.lowering import GraphHandle
from aiida.engine.processes.graphs.run import GraphRun
from aiida.engine.processes.persistence import CheckpointPayload
from tests.engine.processes.graphs.programs import calls, inline_collections
from tests.engine.processes.graphs.programs.results import DivisionErrors, InputErrors

pytestmark = pytest.mark.presto


@pytest.mark.parametrize(
    ('declaration', 'given', 'expected'),
    [
        (inline_collections.aggregate, {'values': [1, 2, 3], 'mapping': {'x': -4}, 'text': 'abcde'}, 12),
        (inline_collections.displays, {'value': 2}, 7),
        (inline_collections.encoded, {'text': 'A', 'encoding': 'ascii'}, 65),
        (inline_collections.mapped, {'values': [-1, 2, 3], 'factor': 3}, 17),
        (inline_collections.rebuilt, {'mapping': {'X': 2, 'Y': 9}}, 5),
        (inline_collections.ranged, {'size': 4}, 14),
        (inline_collections.member_test, {'values': [1, 2], 'value': 2}, True),
    ],
)
@pytest.mark.usefixtures('aiida_profile_clean')
def test_collection_expressions(declaration: GraphHandle, given: dict[str, object], expected: int) -> None:
    """The saved expression plan runs with only its declared calculation."""
    template = declaration.build()
    assert GraphIR.from_dict(json.loads(json.dumps(template.to_dict()))) == template
    outputs, node = run_get_node(declaration, **given)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


@pytest.mark.parametrize(
    ('declaration', 'message'),
    [
        (inline_collections.untyped, 'known element type'),
        (inline_collections.wrong_index, 'integer index'),
        (inline_collections.bad_builtin, 'requires a non-nullable integer'),
        (inline_collections.non_boolean_filter, 'require non-nullable bool'),
        (inline_collections.wrong_member, 'compatible scalar member'),
        (inline_collections.shadowed_len, 'both a wire and a declaration'),
        (inline_collections.mapping_keys, r'member `dict\.keys` is not supported'),
        (inline_collections.mapping_values, r'member `dict\.values` is not supported'),
    ],
)
def test_collection_types_at_build(declaration: GraphHandle, message: str) -> None:
    """Reject unsound indexing and unsupported builtin calls at their source."""
    with pytest.raises(GraphLanguageError, match=message):
        declaration.build()


def test_dict_items_lowers_to_member_call() -> None:
    """Mapping iteration uses the same call representation as scalar methods."""
    template = inline_collections.rebuilt.build()
    saved = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
    calls = [step.expression for step in saved.steps if isinstance(step, ExprStep)]
    assert isinstance(calls[0], MemberCall)
    assert calls[0].member == 'items'


@pytest.mark.usefixtures('aiida_profile_clean')
def test_collection_input_validates_nested_members() -> None:
    valid = orm.List([{'x': 9}]).store()
    outputs, node = run_get_node(inline_collections.nested_members, values=orm.load_node(valid.pk))
    assert node.is_finished_ok
    assert node.inputs.graph_inputs['values'].uuid == valid.uuid
    assert outputs['result'].value == 9

    with pytest.raises(GraphValidationError, match=r"values\[0\]\['x'\].*expected int.*got str"):
        run_get_node(inline_collections.nested_members, values=[{'x': 'bad'}])


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('value, kind', [('bad', 'str'), (True, 'bool')])
def test_native_collection_input_validates_members(value: object, kind: str) -> None:
    with pytest.raises(GraphValidationError, match=rf'values\[0\]: expected int, got {kind}'):
        run_get_node(inline_collections.reverse, values=[value])


@pytest.mark.usefixtures('aiida_profile_clean')
def test_task_rejects_invalid_output_members() -> None:
    _, node = run_get_node(inline_collections.invalid_collection_output)
    assert node.is_failed
    [producer] = node.called
    assert producer.is_excepted
    assert 'result[0]: expected int, got str' in producer.exception


@pytest.mark.parametrize(
    ('declaration', 'message'),
    [
        (inline_collections.mismatched_branch, 'branch.*members.*incompatible'),
        (inline_collections.mismatched_implicit_else, 'branch.*members.*incompatible'),
        (inline_collections.mismatched_loop, 'loop.*incompatible'),
        (inline_collections.mismatched_loop_members, 'loop.*members.*incompatible'),
    ],
)
def test_control_flow_rejects_incompatible_contracts(declaration: GraphHandle, message: str) -> None:
    with pytest.raises(GraphTypeCheckError, match=message):
        declaration.build()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_branch_selection_returns_collection_member() -> None:
    outputs, node = run_get_node(inline_collections.select_in_branch, flag=True, values=[9], result=0)
    assert node.is_finished_ok
    assert outputs['result'].value == 9


def test_display_cannot_wire_to_scalar() -> None:
    """Recognizing a collection expression does not make it a scalar port value."""
    with pytest.raises(GraphTypeCheckError, match=r'list.*cannot feed.*int'):
        calls.list_argument.build()


def test_builtin_runtime_error() -> None:
    """Do not delegate to the Python codec registry for an unsupported encoding."""
    run = GraphRun(inline_collections.encoded.build(), given={'text': 'A', 'encoding': 'rot13'})
    with pytest.raises(GraphRuntimeError, match='does not support the encoding'):
        run.step()


def test_collection_checkpoint() -> None:
    """A resumed runner retains the native list used by a pending consumer."""
    template = inline_collections.reverse.build()
    given = {'values': [1, 2, 3]}
    run = GraphRun(template, given=given)
    [pending] = run.step().starts
    assert pending.inputs == {'x': 3, 'y': 0}
    payload = CheckpointPayload({'run': run.to_dict()})
    saved = _checkpoint_pickle.loads_unsafe(_checkpoint_pickle.dumps(payload))['run']
    restored = GraphRun.from_dict(template, given, saved)
    assert restored.passed['inline']['result'] == [3, 2, 1]
    assert restored.step().starts == []


def test_comprehension_shadowing_in_region() -> None:
    """The list variable is lexical, not an assignment to the enclosing wire."""
    template = inline_collections.scoped.build()
    assert GraphIR.from_dict(json.loads(json.dumps(template.to_dict()))) == template


def test_comprehension_result_survives_checkpoint() -> None:
    """The mapped list stays native and can be reused after resumption."""
    template = inline_collections.mapped.build()
    given = {'values': [-1, 2, 3], 'factor': 3}
    run = GraphRun(template, given=given)
    [pending] = run.step().starts
    assert pending.inputs == {'x': 15, 'y': 2}
    payload = CheckpointPayload({'run': run.to_dict()})
    saved = _checkpoint_pickle.loads_unsafe(_checkpoint_pickle.dumps(payload))['run']
    restored = GraphRun.from_dict(template, given, saved)
    assert restored.passed['inline']['result'] == [6, 9]
    assert restored.step().starts == []


@pytest.mark.usefixtures('aiida_profile_clean')
def test_registered_scalar_projection() -> None:
    """A literal binding and scalar node projection both feed the consumer."""
    declaration = inline_collections.scalar_node
    template = declaration.build()
    assert GraphIR.from_dict(json.loads(json.dumps(template.to_dict()))) == template
    outputs, _ = run_get_node(declaration, value=orm.Int(4))
    assert outputs['result'].value == 5


@pytest.mark.usefixtures('aiida_profile_clean')
def test_enum_member_in_expression() -> None:
    """Equivalent stored enum members match without relying on node identity."""
    declaration = inline_collections.enum_match
    template = declaration.build()
    assert GraphIR.from_dict(json.loads(json.dumps(template.to_dict()))) == template
    positive, _ = run_get_node(declaration, value=orm.EnumData(member=DivisionErrors.ZERO_DENOMINATOR))
    negative, _ = run_get_node(declaration, value=orm.EnumData(member=next(iter(InputErrors))))
    assert positive['result'].value is True
    assert negative['result'].value is False


@pytest.mark.usefixtures('aiida_profile_clean')
def test_element_type_through_graph_boundary() -> None:
    """An outer graph can read the typed member of a subgraph's result."""
    declaration = inline_collections.graph_collection
    template = declaration.build()
    assert GraphIR.from_dict(json.loads(json.dumps(template.to_dict()))) == template
    outputs, _ = run_get_node(declaration, values=[9])
    assert outputs['result'].value == 10
