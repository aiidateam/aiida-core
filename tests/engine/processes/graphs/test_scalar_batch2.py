###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Mixed `bool + int` addition running inline.

Covers :mod:`tests.engine.processes.graphs.programs.scalar_batch2`: `bool + int` in
either order (and `bool + bool`) counts `True` as `1` and computes a plain Python
`int` wired into an explicit task argument. Other operators keep rejecting `bool`,
and `bool` never mixes with `float`.
"""

import json

import pytest

from aiida.common.exceptions import GraphLanguageError
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.ir import ExpressionTask, GraphIR
from tests.engine.processes.graphs.programs import scalar_batch2

pytestmark = pytest.mark.presto


def _expressions(template: GraphIR) -> list[ExpressionTask]:
    """Return the inline expression steps of a template, in declaration order."""
    return [task for task in template.tasks if isinstance(task, ExpressionTask)]


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(scalar_batch2.bool_add_left, {'flag': True, 'x': 2}, 3, id='left-true'),
        pytest.param(scalar_batch2.bool_add_left, {'flag': False, 'x': 2}, 2, id='left-false'),
        pytest.param(scalar_batch2.bool_add_right, {'x': 2, 'flag': True}, 3, id='right-true'),
        pytest.param(scalar_batch2.bool_add_both, {'first': True, 'second': True}, 2, id='both-true'),
        pytest.param(scalar_batch2.bool_add_both, {'first': True, 'second': False}, 1, id='mixed'),
        pytest.param(scalar_batch2.bool_add_literal, {'flag': True}, 2, id='literal'),
    ],
)
def test_bool_add_runs(declaration, inputs, expected) -> None:
    """Each mixed addition lowers to one expression step and runs through one task."""
    template = declaration.build()
    assert len(_expressions(template)) == 1
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


def test_bool_add_json_roundtrip() -> None:
    """Stored mixed-addition declarations rebuild the same typed expression tree."""
    template = scalar_batch2.bool_add_left.build()
    rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
    assert rebuilt == template
    assert len(_expressions(rebuilt)) == 1


@pytest.mark.parametrize(
    'declaration, message',
    [
        pytest.param(scalar_batch2.reject_bool_float, 'only with `int`', id='bool-float'),
        pytest.param(scalar_batch2.reject_bool_sub, 'do not support inline arithmetic', id='bool-sub'),
    ],
)
def test_bool_add_rejection(declaration, message) -> None:
    """Unsupported boolean mixes fail at build time with a source diagnostic."""
    with pytest.raises(GraphLanguageError, match=message):
        declaration.build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(scalar_batch2.concat_wires, {'first': 'a', 'second': 'b'}, 'ab', id='wires'),
        pytest.param(scalar_batch2.concat_literal, {'name': 'world'}, 'hello, world', id='literal'),
        pytest.param(scalar_batch2.concat_orm, {'first': 'a', 'second': 'b'}, 'ab', id='orm'),
    ],
)
def test_concat_runs(declaration, inputs, expected) -> None:
    """Each concatenation lowers to one expression step and runs through one task."""
    template = declaration.build()
    assert len(_expressions(template)) == 1
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


def test_concat_json_roundtrip() -> None:
    """Stored concatenations rebuild the same typed expression tree."""
    template = scalar_batch2.concat_wires.build()
    rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
    assert rebuilt == template
    assert len(_expressions(rebuilt)) == 1


@pytest.mark.parametrize(
    'declaration, message',
    [
        pytest.param(scalar_batch2.reject_str_int, 'only', id='str-int'),
        pytest.param(scalar_batch2.reject_str_sub, 'not `str`', id='str-sub'),
    ],
)
def test_concat_rejection(declaration, message) -> None:
    """Unsupported string mixes fail at build time with a source diagnostic."""
    with pytest.raises(GraphLanguageError, match=message):
        declaration.build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(scalar_batch2.lower_wire, {'name': 'HeLLo'}, 'hello', id='wire'),
        pytest.param(scalar_batch2.lower_literal, {}, 'hello', id='literal'),
        pytest.param(scalar_batch2.lower_concat, {'first': 'AA', 'second': 'BB'}, 'aabb', id='concat'),
        pytest.param(scalar_batch2.lower_orm, {'name': 'MiXeD'}, 'mixed', id='orm'),
    ],
)
def test_lower_runs(declaration, inputs, expected) -> None:
    """Each `lower()` lowers to one builtin step and runs through one task."""
    template = declaration.build()
    assert len(_expressions(template)) >= 1
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


def test_lower_json_roundtrip() -> None:
    """Stored `lower()` declarations rebuild the same typed expression tree."""
    template = scalar_batch2.lower_wire.build()
    rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
    assert rebuilt == template
    assert len(_expressions(rebuilt)) == 1


@pytest.mark.parametrize(
    'declaration, message',
    [
        pytest.param(scalar_batch2.reject_lower_args, 'takes no arguments', id='args'),
        pytest.param(scalar_batch2.reject_lower_int, 'read `str`', id='int'),
        pytest.param(scalar_batch2.reject_lower_direct, 'cannot return them directly', id='direct'),
    ],
)
def test_lower_rejection(declaration, message) -> None:
    """Unsupported `lower()` forms fail at build time with a source diagnostic."""
    with pytest.raises(GraphLanguageError, match=message):
        declaration.build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(scalar_batch2.startswith_wire, {'name': 'hello', 'prefix': 'he'}, True, id='true'),
        pytest.param(scalar_batch2.startswith_wire, {'name': 'hello', 'prefix': 'lo'}, False, id='false'),
        pytest.param(scalar_batch2.startswith_literal, {'name': 'hello world'}, True, id='literal'),
        pytest.param(scalar_batch2.startswith_lowered, {'name': 'HELLO'}, True, id='lowered'),
        pytest.param(scalar_batch2.negated_startswith, {'name': 'hello', 'prefix': 'he'}, False, id='negated'),
    ],
)
def test_startswith_runs(declaration, inputs, expected) -> None:
    """Each `startswith` lowers to one builtin step and runs through one task."""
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
        pytest.param({'name': 'hello', 'prefix': 'he'}, 1, id='match'),
        pytest.param({'name': 'hello', 'prefix': 'xy'}, 2, id='no-match'),
    ],
)
def test_branch_on_startswith(inputs, expected) -> None:
    """An `if` tests an inline `startswith` directly, running only the taken side."""
    outputs, node = run_get_node(scalar_batch2.choose_by_prefix, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected


def test_startswith_json_roundtrip() -> None:
    """Stored `startswith` declarations rebuild the same typed expression tree."""
    template = scalar_batch2.startswith_wire.build()
    rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
    assert rebuilt == template
    assert len(_expressions(rebuilt)) == 1


@pytest.mark.parametrize(
    'declaration, message',
    [
        pytest.param(scalar_batch2.reject_startswith_arity, 'one positional prefix', id='arity'),
        pytest.param(scalar_batch2.reject_startswith_int, 'read `str`', id='int'),
        pytest.param(scalar_batch2.reject_startswith_direct, 'cannot return them directly', id='direct'),
    ],
)
def test_startswith_rejection(declaration, message) -> None:
    """Unsupported `startswith()` forms fail at build time with a source diagnostic."""
    with pytest.raises(GraphLanguageError, match=message):
        declaration.build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(scalar_batch2.format_padded, {'count': 42}, '0042', id='padded'),
        pytest.param(scalar_batch2.format_padded, {'count': 0}, '0000', id='zero'),
        pytest.param(
            scalar_batch2.format_mixed,
            {'name': 'run', 'count': 7, 'ratio': 1.234, 'flag': True},
            'run-7-1.23-True',
            id='mixed',
        ),
        pytest.param(scalar_batch2.format_concat, {'count': 7}, '0007.txt', id='concat'),
        pytest.param(scalar_batch2.format_lowered, {'name': 'ABC'}, 'abc!', id='lowered'),
        pytest.param(scalar_batch2.format_plain, {'name': 'a', 'count': 1}, 'a1', id='plain'),
    ],
)
def test_fstring_runs(declaration, inputs, expected) -> None:
    """Each f-string lowers to one expression step and runs through one task."""
    template = declaration.build()
    assert len(_expressions(template)) >= 1
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


def test_fstring_json_roundtrip() -> None:
    """Stored f-strings rebuild the same typed expression tree."""
    template = scalar_batch2.format_mixed.build()
    rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
    assert rebuilt == template
    assert len(_expressions(rebuilt)) == 1


@pytest.mark.parametrize(
    'declaration, message',
    [
        pytest.param(scalar_batch2.reject_format_conversion, 'without `!s`', id='conversion'),
        pytest.param(scalar_batch2.reject_format_spec, 'unsupported integer format', id='spec'),
        pytest.param(scalar_batch2.reject_format_none, 'present scalar wires', id='none'),
        pytest.param(scalar_batch2.reject_format_direct, 'cannot return them directly', id='direct'),
    ],
)
def test_fstring_rejection(declaration, message) -> None:
    """Unsupported f-strings fail at build time with a source diagnostic."""
    with pytest.raises(GraphLanguageError, match=message):
        declaration.build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(scalar_batch2.len_str, {'name': 'hello'}, 5, id='str'),
        pytest.param(scalar_batch2.len_str, {'name': ''}, 0, id='empty-str'),
        pytest.param(scalar_batch2.len_list, {'values': [1, 2, 3]}, 3, id='list'),
        pytest.param(scalar_batch2.len_list, {'values': []}, 0, id='empty-list'),
        pytest.param(scalar_batch2.len_nested, {'values': [1, 2]}, 3, id='nested'),
        pytest.param(scalar_batch2.len_lowered, {'name': 'ABC'}, 3, id='lowered'),
        pytest.param(scalar_batch2.len_float_list, {'values': [1.5, 2.5]}, 2, id='float-list'),
    ],
)
def test_len_runs(declaration, inputs, expected) -> None:
    """Each `len()` lowers to one builtin step and runs through one task."""
    template = declaration.build()
    assert len(_expressions(template)) >= 1
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


def test_len_json_roundtrip() -> None:
    """Stored `len()` declarations rebuild the same typed expression tree."""
    template = scalar_batch2.len_list.build()
    rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
    assert rebuilt == template
    assert len(_expressions(rebuilt)) == 1


@pytest.mark.parametrize(
    'declaration, message',
    [
        pytest.param(scalar_batch2.reject_len_arity, 'one positional value', id='arity'),
        pytest.param(scalar_batch2.reject_len_int, 'reads `str`', id='int'),
        pytest.param(scalar_batch2.reject_len_direct, 'cannot return them directly', id='direct'),
    ],
)
def test_len_rejection(declaration, message) -> None:
    """Unsupported `len()` forms fail at build time with a source diagnostic."""
    with pytest.raises(GraphLanguageError, match=message):
        declaration.build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(scalar_batch2.abs_wire, {'x': -3}, 3, id='negative'),
        pytest.param(scalar_batch2.abs_wire, {'x': 3}, 3, id='positive'),
        pytest.param(scalar_batch2.abs_wire, {'x': 0}, 0, id='zero'),
        pytest.param(scalar_batch2.abs_nested, {'x': -3}, 4, id='nested'),
        pytest.param(scalar_batch2.abs_compared, {'x': -3}, True, id='compared-true'),
        pytest.param(scalar_batch2.abs_compared, {'x': 1}, False, id='compared-false'),
    ],
)
def test_abs_runs(declaration, inputs, expected) -> None:
    """Each `abs()` lowers to one builtin step and runs through one task."""
    template = declaration.build()
    assert len(_expressions(template)) >= 1
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


def test_abs_json_roundtrip() -> None:
    """Stored `abs()` declarations rebuild the same typed expression tree."""
    template = scalar_batch2.abs_wire.build()
    rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
    assert rebuilt == template
    assert len(_expressions(rebuilt)) == 1


@pytest.mark.parametrize(
    'declaration, message',
    [
        pytest.param(scalar_batch2.reject_abs_float, 'not `bool` or `float`', id='float'),
        pytest.param(scalar_batch2.reject_abs_bool, 'not `bool`', id='bool'),
        pytest.param(scalar_batch2.reject_abs_direct, 'cannot return them directly', id='direct'),
    ],
)
def test_abs_rejection(declaration, message) -> None:
    """Unsupported `abs()` forms fail at build time with a source diagnostic."""
    with pytest.raises(GraphLanguageError, match=message):
        declaration.build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(scalar_batch2.sum_ints, {'values': [1, 2, 3]}, 6, id='ints'),
        pytest.param(scalar_batch2.sum_ints, {'values': []}, 0, id='empty-ints'),
        pytest.param(scalar_batch2.sum_floats, {'values': [1.5, 2.5]}, 4.0, id='floats'),
        pytest.param(scalar_batch2.sum_floats, {'values': []}, 0.0, id='empty-floats'),
        pytest.param(scalar_batch2.sum_start, {'values': [1, 2], 'start': 10}, 13, id='start'),
        pytest.param(scalar_batch2.sum_start, {'values': [], 'start': 5}, 5, id='empty-start'),
        pytest.param(scalar_batch2.sum_mapped, {'values': [1, 2]}, 6, id='mapped'),
        pytest.param(scalar_batch2.sum_nested, {'values': [1, 2]}, 4, id='nested'),
    ],
)
def test_sum_runs(declaration, inputs, expected) -> None:
    """Each `sum()` lowers to builtin steps and runs through one task."""
    template = declaration.build()
    assert len(_expressions(template)) >= 1
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


def test_sum_json_roundtrip() -> None:
    """Stored `sum()` declarations rebuild the same typed expression tree."""
    template = scalar_batch2.sum_mapped.build()
    rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
    assert rebuilt == template
    assert len(_expressions(rebuilt)) == 2


@pytest.mark.usefixtures('aiida_profile_clean')
def test_sum_rejects_non_finite() -> None:
    """The runtime rejects non-finite intermediates instead of storing them."""
    from aiida.common.exceptions import GraphRuntimeError

    with pytest.raises(GraphRuntimeError, match='non-finite'):
        run_get_node(scalar_batch2.sum_floats, values=[1e308, 1e308])


@pytest.mark.parametrize(
    'declaration, message',
    [
        pytest.param(scalar_batch2.reject_sum_task, 'or an earlier map', id='task'),
        pytest.param(scalar_batch2.reject_sum_start_type, 'takes an `int` start', id='start-type'),
        pytest.param(scalar_batch2.reject_sum_direct, 'cannot return them directly', id='direct'),
    ],
)
def test_sum_rejection(declaration, message) -> None:
    """Unsupported `sum()` forms fail at build time with a source diagnostic."""
    with pytest.raises(GraphLanguageError, match=message):
        declaration.build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(scalar_batch2.encode_utf8, {'text': 'hello'}, 5, id='utf8'),
        pytest.param(scalar_batch2.encode_utf8, {'text': 'héllo'}, 6, id='multibyte'),
        pytest.param(scalar_batch2.encode_ascii, {'text': 'abc'}, 3, id='ascii'),
        pytest.param(scalar_batch2.encode_lowered, {'name': 'ABC'}, 3, id='lowered'),
    ],
)
def test_bytes_runs(declaration, inputs, expected) -> None:
    """Each `bytes()` lowers to one builtin step and runs through one task."""
    template = declaration.build()
    assert len(_expressions(template)) == 1
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


def test_bytes_json_roundtrip() -> None:
    """Stored `bytes()` declarations rebuild the same typed expression tree."""
    template = scalar_batch2.encode_utf8.build()
    rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
    assert rebuilt == template
    assert len(_expressions(rebuilt)) == 1


def test_bytes_checkpoint_only() -> None:
    """A `bytes` task input is checkpoint-only, so no provenance link stores it."""
    from aiida.common.links import LinkType

    outputs, node = run_get_node(scalar_batch2.encode_utf8, text='hello')
    assert node.is_finished_ok
    assert outputs['result'].value == 5
    assert len(node.called) == 1
    child = node.called[0]
    assert child.base.links.get_incoming(link_type=LinkType.INPUT_CALC).all() == []


@pytest.mark.parametrize(
    'declaration, message',
    [
        pytest.param(scalar_batch2.reject_bytes_encoding, 'unsupported encoding', id='encoding'),
        pytest.param(scalar_batch2.reject_bytes_wire, 'known at build time', id='wire'),
        pytest.param(scalar_batch2.reject_bytes_int, 'read `str`', id='int'),
        pytest.param(scalar_batch2.reject_bytes_direct, 'cannot return them directly', id='direct'),
    ],
)
def test_bytes_rejection(declaration, message) -> None:
    """Unsupported `bytes()` forms fail at build time with a source diagnostic."""
    with pytest.raises(GraphLanguageError, match=message):
        declaration.build()
