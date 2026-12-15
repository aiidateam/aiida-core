###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Execution contracts for string methods in graph bodies.

Covers :mod:`tests.engine.processes.graphs.programs.string_expressions`: string
methods and format strings run as ordinary Python between task boundaries, only
the declared tasks dispatch as children, and the graph returns the consuming
task's node. Ill-typed member calls fail during build through the type checker;
invalid operands the checker was told to ignore raise Python's own errors.
"""

import pytest

from aiida import orm
from aiida.common.exceptions import GraphTypeCheckError
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.lowering import GraphHandle
from tests.engine.processes.graphs.programs import ill_typed, string_expressions

pytestmark = pytest.mark.presto


@pytest.mark.parametrize(
    ('declaration', 'message'),
    [
        pytest.param(ill_typed.lower_with_argument, 'Too many arguments for "lower"', id='lower-args'),
        pytest.param(ill_typed.startswith_missing_prefix, 'Too few arguments for "startswith"', id='missing-prefix'),
        pytest.param(ill_typed.startswith_keyword_prefix, 'Unexpected keyword argument "prefix"', id='keyword-prefix'),
        pytest.param(ill_typed.startswith_wrong_prefix_type, 'Argument 1 to "startswith"', id='prefix-arg-type'),
    ],
)
def test_ill_typed_string_source_fails_during_build(isolated_graph, declaration: GraphHandle, message: str) -> None:
    """Bad member arguments fail before execution through the type checker."""
    with pytest.raises(GraphTypeCheckError, match=message):
        isolated_graph(declaration).build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'given', 'expected'),
    [
        pytest.param(string_expressions.unknown_string_member, {}, False, id='unknown-member'),
        pytest.param(
            string_expressions.lower_on_nullable,
            {'value': 'READY'},
            True,
            id='nullable-receiver',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(string_expressions.dynamic_spec, {'value': 'ab', 'spec': '>4'}, '  ab', id='dynamic-format'),
        pytest.param(
            string_expressions.string_pipeline,
            {'value': '  READY   Set! ', 'start': None},
            'ready-set.',
            id='pipeline-match',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            string_expressions.string_pipeline,
            {'value': '  READY   Set! ', 'start': 1},
            '',
            id='pipeline-miss',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            string_expressions.string_tuple_prefix,
            {'value': 'all set'},
            True,
            id='tuple-prefix',
        ),
        pytest.param(
            string_expressions.encoded_mapping_keys,
            {'values': {'a': 0, 'b': 1}},
            0x6162 + 1,
            id='encoded-keys',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            string_expressions.formatted_wire,
            {'value': 'Ready'},
            'ready 0.67',
            id='format',
        ),
        pytest.param(
            string_expressions.lower_wire,
            {'value': 'Ready'},
            True,
            id='lower-wire',
        ),
        pytest.param(
            string_expressions.startswith_wire,
            {'value': 'Ready'},
            True,
            id='startswith-wire',
        ),
    ],
)
def test_string_members_run_natively(declaration: GraphHandle, given: dict, expected: object) -> None:
    """String members and format strings run inside a block and feed the consuming task."""
    outputs, node = run_get_node(declaration, **given)
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'given', 'error'),
    [
        pytest.param(string_expressions.lower_on_int, {'value': 1}, AttributeError, id='int-receiver'),
        pytest.param(string_expressions.incorrect_spec, {'value': 'a'}, ValueError, id='format-type'),
        pytest.param(
            string_expressions.wrong_join_element,
            {'values': [1, 2]},
            TypeError,
            id='join-element-type',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
    ],
)
def test_invalid_string_operands_raise_python_errors(
    declaration: GraphHandle, given: dict, error: type[Exception]
) -> None:
    """Receivers and operands the checker was told to ignore raise Python's own error at runtime."""
    with pytest.raises(error):
        run_get_node(declaration, **given)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'consumer'),
    [
        pytest.param(string_expressions.check_label, 'is_ready', id='lower'),
        pytest.param(string_expressions.check_prefix, 'flag_ready', id='startswith'),
    ],
)
def test_string_execution_launches_only_declared_tasks(declaration: GraphHandle, consumer: str) -> None:
    """The runner evaluates the expression: only the two tasks dispatch as children."""
    outputs, node = run_get_node(declaration)
    assert node.is_finished_ok
    assert isinstance(outputs['result'], orm.Bool)
    assert outputs['result'].value is True
    assert len(node.called) == 2
    assert {child.process_label for child in node.called} == {'read_label', consumer}


@pytest.mark.usefixtures('aiida_profile_clean')
def test_graph_returns_consuming_task_node_not_native_string() -> None:
    """The graph output is the node returned by `is_ready`, not the native lowered string."""
    outputs, node = run_get_node(string_expressions.check_label)
    assert node.is_finished_ok
    assert isinstance(outputs['result'], orm.Bool)
    assert outputs['result'].value is True
    assert not isinstance(outputs['result'], orm.Str)
