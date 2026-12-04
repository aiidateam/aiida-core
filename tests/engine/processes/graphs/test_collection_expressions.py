###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Build, execute, and resume typed collection expressions."""

import json
import typing as t

import pytest

from aiida import orm
from aiida.common.exceptions import GraphLanguageError, GraphRuntimeError, GraphTypeCheckError, GraphValidationError
from aiida.engine import Forward, _checkpoint_pickle, graph, run_get_node, task
from aiida.engine.processes.graphs.ir import GraphIR
from aiida.engine.processes.graphs.lowering import GraphHandle
from aiida.engine.processes.graphs.run import GraphRun
from aiida.engine.processes.persistence import CheckpointPayload
from tests.engine.processes.graphs.programs import calls, collection_expressions, parameters
from tests.engine.processes.graphs.programs.results import DivisionErrors, InputErrors

pytestmark = pytest.mark.presto


@pytest.mark.parametrize(
    ('declaration', 'given', 'expected'),
    [
        (collection_expressions.aggregate, {'values': [1, 2, 3], 'mapping': {'x': -4}, 'text': 'abcde'}, 12),
        (collection_expressions.displays, {'value': 2}, 7),
        (collection_expressions.encoded, {'text': 'A', 'encoding': 'ascii'}, 65),
        (collection_expressions.member_test, {'values': [1, 2], 'value': 2}, True),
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
        (collection_expressions.untyped, 'known element type'),
        (collection_expressions.wrong_index, 'integer index'),
        (collection_expressions.bad_builtin, 'requires a non-nullable integer'),
        (collection_expressions.wrong_member, 'compatible scalar member'),
        (collection_expressions.shadowed_len, 'both a wire and a declaration'),
        (collection_expressions.mapping_keys, r'member `dict\.keys` is not supported'),
        (collection_expressions.mapping_values, r'member `dict\.values` is not supported'),
    ],
)
def test_collection_types_at_build(declaration: GraphHandle, message: str) -> None:
    """Reject unsound indexing and unsupported builtin calls at their source."""
    with pytest.raises(GraphLanguageError, match=message):
        declaration.build()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_collection_input_validates_nested_members() -> None:
    valid = orm.List([{'x': 9}]).store()
    outputs, node = run_get_node(collection_expressions.nested_members, values=orm.load_node(valid.pk))
    assert node.is_finished_ok
    assert node.inputs.graph_inputs['values'].uuid == valid.uuid
    assert outputs['result'].value == 9

    with pytest.raises(GraphValidationError, match=r"values\[0\]\['x'\].*expected int.*got str"):
        run_get_node(collection_expressions.nested_members, values=[{'x': 'bad'}])


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('value, kind', [('bad', 'str'), (True, 'bool')])
def test_native_collection_input_validates_members(value: object, kind: str) -> None:
    with pytest.raises(GraphValidationError, match=rf'values\[0\]: expected int, got {kind}'):
        run_get_node(collection_expressions.reverse, values=[value])


@pytest.mark.usefixtures('aiida_profile_clean')
def test_nullable_collection_still_validates_members() -> None:
    with pytest.raises(GraphValidationError, match=r'values\[0\]: expected int, got str'):
        run_get_node(parameters.optional_collection, values=['bad'])


@pytest.mark.usefixtures('aiida_profile_clean')
def test_task_rejects_invalid_output_members() -> None:
    _, node = run_get_node(collection_expressions.invalid_collection_output)
    assert node.is_failed
    [producer] = node.called
    assert producer.is_excepted
    assert 'result[0]: expected int, got str' in producer.exception


@pytest.mark.parametrize(
    ('declaration', 'message'),
    [
        (collection_expressions.mismatched_loop, 'loop.*incompatible'),
    ],
)
def test_control_flow_rejects_incompatible_contracts(declaration: GraphHandle, message: str) -> None:
    with pytest.raises(GraphTypeCheckError, match=message):
        declaration.build()


def test_loop_checks_feedback_members_against_initial_contract() -> None:
    with pytest.raises(GraphTypeCheckError, match=r'loop .* state `values` members has incompatible types'):
        collection_expressions.mismatched_loop_members.build()


def test_branch_checks_joined_collection_member_at_consumer() -> None:
    with pytest.raises(GraphTypeCheckError, match=r'dependency .* `int` or `str` cannot feed `int`'):
        collection_expressions.mismatched_branch.build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(('flag', 'length'), [(True, 1), (False, 2)])
def test_branch_joins_collection_members_with_implicit_else(flag: bool, length: int) -> None:
    outputs, node = run_get_node(collection_expressions.join_collection_implicit_else, flag=flag, values=[3, 4])
    assert node.is_finished_ok
    assert outputs['result'].value == length


@pytest.mark.usefixtures('aiida_profile_clean')
def test_branch_selection_returns_collection_member() -> None:
    outputs, node = run_get_node(collection_expressions.select_in_branch, flag=True, values=[9], result=0)
    assert node.is_finished_ok
    assert outputs['result'].value == 9


def test_display_cannot_wire_to_scalar() -> None:
    """Recognizing a collection expression does not make it a scalar port value."""
    with pytest.raises(GraphTypeCheckError, match=r'list.*cannot feed.*int'):
        calls.list_argument.build()


def test_builtin_runtime_error() -> None:
    """Do not delegate to the Python codec registry for an unsupported encoding."""
    run = GraphRun(collection_expressions.encoded.build(), given={'text': 'A', 'encoding': 'rot13'})
    with pytest.raises(GraphRuntimeError, match='does not support the encoding'):
        run.step()


def test_collection_checkpoint() -> None:
    """A resumed runner retains the native list used by a pending consumer."""
    template = collection_expressions.reverse.build()
    given = {'values': [1, 2, 3]}
    run = GraphRun(template, given=given)
    [pending] = run.step().starts
    assert pending.inputs == {'x': 3, 'y': 0}
    payload = CheckpointPayload({'run': run.to_dict()})
    saved = _checkpoint_pickle.loads_unsafe(_checkpoint_pickle.dumps(payload))['run']
    restored = GraphRun.from_dict(template, given, saved)
    assert restored.passed['expression']['result'] == [3, 2, 1]
    assert restored.step().starts == []


@pytest.mark.usefixtures('aiida_profile_clean')
def test_registered_scalar_projection() -> None:
    """A literal binding and scalar node projection both feed the consumer."""
    declaration = collection_expressions.scalar_node
    template = declaration.build()
    assert GraphIR.from_dict(json.loads(json.dumps(template.to_dict()))) == template
    outputs, _ = run_get_node(declaration, value=orm.Int(4))
    assert outputs['result'].value == 5


@pytest.mark.usefixtures('aiida_profile_clean')
def test_enum_member_in_expression() -> None:
    """Equivalent stored enum members match without relying on node identity."""
    declaration = collection_expressions.enum_match
    template = declaration.build()
    assert GraphIR.from_dict(json.loads(json.dumps(template.to_dict()))) == template
    positive, _ = run_get_node(declaration, value=orm.EnumData(member=DivisionErrors.ZERO_DENOMINATOR))
    negative, _ = run_get_node(declaration, value=orm.EnumData(member=next(iter(InputErrors))))
    assert positive['result'].value is True
    assert negative['result'].value is False


@pytest.mark.usefixtures('aiida_profile_clean')
def test_element_type_through_graph_boundary() -> None:
    """An outer graph can read the typed member of a subgraph's result."""
    declaration = collection_expressions.graph_collection
    template = declaration.build()
    assert GraphIR.from_dict(json.loads(json.dumps(template.to_dict()))) == template
    outputs, _ = run_get_node(declaration, values=[9])
    assert outputs['result'].value == 10


@task
def total(values: list[int]) -> int:
    return sum(values)


@task
def lookup(values: dict[str, int]) -> int:
    return values['x']


@graph
def forwarded(bundle: t.Annotated[t.Any, Forward(total)]) -> int:
    return total(**bundle)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_forwarded_collection_validates_members() -> None:
    template = forwarded.build()
    assert GraphIR.from_dict(template.to_dict()) == template
    with pytest.raises(GraphValidationError, match=r'values\[0\]: expected int, got str'):
        run_get_node(forwarded, bundle={'values': ['bad']})


@graph
def wrong_member(text: str) -> int:
    return total(values=[text])


def test_expression_collection_edge_checks_members() -> None:
    with pytest.raises(GraphTypeCheckError, match=r'members.*`str` cannot feed `int`'):
        wrong_member.build()


@graph
def direct(value: int) -> int:
    return lookup(values={'x': value + 1})


@pytest.mark.usefixtures('aiida_profile_clean')
def test_computed_dict_can_bind_directly_to_leaf() -> None:
    outputs, node = run_get_node(direct, value=3)
    assert node.is_finished_ok
    assert outputs['result'].value == 4
