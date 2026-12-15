###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Execute typed collection expressions and validate collection boundaries."""

import pytest

from aiida import orm
from aiida.common.exceptions import GraphTypeCheckError, GraphValidationError
from aiida.engine import run_get_node
from aiida.engine.processes.graphs.lowering import GraphHandle
from tests.engine.processes.graphs.programs import collection_expressions, ill_typed, parameters
from tests.engine.processes.graphs.programs.parity_results import DivisionErrors, InputErrors

pytestmark = pytest.mark.presto


@pytest.mark.parametrize(
    ('declaration', 'given', 'expected'),
    [
        pytest.param(
            collection_expressions.aggregate,
            {'values': [1, 2, 3], 'mapping': {'x': -4}, 'text': 'abcde'},
            12,
            id='aggregate',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(collection_expressions.displays, {'value': 2}, 7, id='displays'),
        pytest.param(collection_expressions.encoded, {'text': 'A', 'encoding': 'ascii'}, 65, id='encoded'),
        pytest.param(
            collection_expressions.mapped,
            {'values': [-1, 2, 3], 'factor': 3},
            17,
            id='mapped',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            collection_expressions.rebuilt,
            {'mapping': {'X': 2, 'Y': 9}},
            5,
            id='rebuilt',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(collection_expressions.ranged, {'size': 4}, 14, id='ranged'),
        pytest.param(collection_expressions.ranged, {'size': 100_001}, 333_338_333_350_000, id='large-range'),
        pytest.param(
            collection_expressions.member_test,
            {'values': [1, 2], 'value': 2},
            True,
            id='member-test',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            collection_expressions.untyped,
            {'values': [3]},
            3,
            id='untyped',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            collection_expressions.non_boolean_filter,
            {'values': [1, 0, 2]},
            3,
            id='int-filter',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            collection_expressions.wrong_member,
            {'values': [1], 'value': 'a'},
            False,
            id='str-in-ints',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            collection_expressions.mapping_keys,
            {'mapping': {'a': 1, 'b': 2}},
            2,
            id='dict-keys',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            collection_expressions.mapping_values,
            {'mapping': {'a': 1, 'b': 2}},
            3,
            id='dict-values',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            collection_expressions.scoped,
            {'values': [1, -2, 3], 'value': 5, 'flag': True},
            9,
            id='scoped-target',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            collection_expressions.bind_mapping_item,
            {'mapping': {'a': 1, 'b': 2}},
            3,
            id='item-name',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            collection_expressions.unpack_nested_item,
            {'mapping': {'a': [1], 'b': [2]}},
            3,
            id='nested-target',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            collection_expressions.unpack_starred_item,
            {'mapping': {'a': 1}},
            1,
            id='starred-target',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            collection_expressions.unpack_list_target,
            {'mapping': {'a': 1, 'b': 2}},
            3,
            id='list-target',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            collection_expressions.direct,
            {'value': 3},
            4,
            id='computed-dict-leaf',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
    ],
)
@pytest.mark.usefixtures('aiida_profile_clean')
def test_collection_expressions(declaration: GraphHandle, given: dict[str, object], expected: int) -> None:
    """Collection expressions run natively with only their declared calculation."""
    outputs, node = run_get_node(declaration, **given)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


@pytest.mark.parametrize(
    ('declaration', 'message'),
    [
        pytest.param(
            ill_typed.wrong_index,
            'No overload variant of "__getitem__"',
            id='wrong-index',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(ill_typed.bad_builtin, 'Argument 1 to "abs"', id='bad-builtin'),
        pytest.param(
            ill_typed.shadowed_len,
            '"int" not callable',
            id='shadowed-len',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            ill_typed.mismatched_loop,
            'Incompatible types in assignment',
            id='loop-state',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            ill_typed.mismatched_loop_members,
            'Incompatible types in assignment',
            id='loop-members',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            ill_typed.mismatched_branch,
            'Incompatible types in assignment',
            id='branch-members',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            ill_typed.join_collection_implicit_else,
            'Incompatible types in assignment',
            id='rebind-other-members',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(ill_typed.list_argument, 'Argument "x" to "__call__"', id='list-to-scalar'),
        pytest.param(
            ill_typed.wrong_collection_member,
            'List item 0 has incompatible type',
            id='member-type',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            ill_typed.unpack_scalar,
            '"int" object is not iterable',
            id='unpack-scalar',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
    ],
)
def test_ill_typed_collections_fail_during_build(isolated_graph, declaration: GraphHandle, message: str) -> None:
    """The type checker rejects unsound indexing, builtins, and member types before execution."""
    with pytest.raises(GraphTypeCheckError, match=message):
        isolated_graph(declaration).build()


@pytest.mark.xfail(strict=True, reason='parity:data-ports')
@pytest.mark.usefixtures('aiida_profile_clean')
def test_collection_input_validates_nested_members() -> None:
    valid = orm.List([{'x': 9}]).store()
    outputs, node = run_get_node(collection_expressions.nested_members, values=orm.load_node(valid.pk))
    assert node.is_finished_ok
    assert node.inputs.graph_inputs['values'].uuid == valid.uuid
    assert outputs['result'].value == 9

    with pytest.raises(GraphValidationError, match=r"values\[0\]\['x'\].*expected int.*got str"):
        run_get_node(collection_expressions.nested_members, values=[{'x': 'bad'}])


@pytest.mark.xfail(strict=True, reason='parity:data-ports')
@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('value, kind', [('bad', 'str'), (True, 'bool')])
def test_native_collection_input_validates_members(value: object, kind: str) -> None:
    with pytest.raises(GraphValidationError, match=rf'values\[0\]: expected int, got {kind}'):
        run_get_node(collection_expressions.reverse, values=[value])


@pytest.mark.xfail(strict=True, reason='parity:data-ports')
@pytest.mark.usefixtures('aiida_profile_clean')
def test_nullable_collection_still_validates_members() -> None:
    with pytest.raises(GraphValidationError, match=r'values\[0\]: expected int, got str'):
        run_get_node(parameters.optional_collection, values=['bad'])


@pytest.mark.xfail(strict=True, reason='parity:data-ports')
@pytest.mark.usefixtures('aiida_profile_clean')
def test_task_rejects_invalid_output_members() -> None:
    _, node = run_get_node(collection_expressions.invalid_collection_output)
    assert node.is_failed
    [producer] = node.called
    assert producer.is_excepted
    assert 'result[0]: expected int, got str' in producer.exception


@pytest.mark.xfail(strict=True, reason='parity:data-ports')
@pytest.mark.usefixtures('aiida_profile_clean')
def test_branch_selection_returns_collection_member() -> None:
    outputs, node = run_get_node(collection_expressions.select_in_branch, flag=True, values=[9], result=0)
    assert node.is_finished_ok
    assert outputs['result'].value == 9


@pytest.mark.usefixtures('aiida_profile_clean')
def test_unknown_encoding_raises_natively() -> None:
    """An encoding outside the codec registry raises Python's own `LookupError`."""
    with pytest.raises(LookupError):
        run_get_node(collection_expressions.encoded, text='A', encoding='rot13')


@pytest.mark.xfail(strict=True, reason='parity:data-ports')
@pytest.mark.usefixtures('aiida_profile_clean')
def test_registered_scalar_projection() -> None:
    """A literal binding and scalar node projection both feed the consumer."""
    outputs, _ = run_get_node(collection_expressions.scalar_node, value=orm.Int(4))
    assert outputs['result'].value == 5


@pytest.mark.xfail(strict=True, reason='parity:data-ports')
@pytest.mark.usefixtures('aiida_profile_clean')
def test_enum_member_in_expression() -> None:
    """Equivalent stored enum members match without relying on node identity."""
    declaration = collection_expressions.enum_match
    positive, _ = run_get_node(declaration, value=orm.EnumData(member=DivisionErrors.ZERO_DENOMINATOR))
    negative, _ = run_get_node(declaration, value=orm.EnumData(member=next(iter(InputErrors))))
    assert positive['result'].value is True
    assert negative['result'].value is False


@pytest.mark.xfail(strict=True, reason='parity:data-ports')
@pytest.mark.usefixtures('aiida_profile_clean')
def test_element_type_through_graph_boundary() -> None:
    """An outer graph can read the typed member of a subgraph's result."""
    outputs, _ = run_get_node(collection_expressions.graph_collection, values=[9])
    assert outputs['result'].value == 10


@pytest.mark.xfail(strict=True, reason='parity:data-ports')
@pytest.mark.usefixtures('aiida_profile_clean')
def test_forwarded_collection_validates_members() -> None:
    with pytest.raises(GraphValidationError, match=r'values\[0\]: expected int, got str'):
        run_get_node(collection_expressions.forwarded, bundle={'values': ['bad']})
