###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Mermaid rendering of block-compiled graphs."""

import inspect
import typing as t

import pytest

from aiida.common.exceptions import GraphTypeCheckError
from aiida.engine.processes.graphs.ir import GraphIR, PythonBlock
from aiida.engine.processes.graphs.python_blocks import _compile_blocks
from aiida.engine.processes.graphs.viz import _label, _node_id, to_mermaid
from tests.engine.processes.graphs.programs import python_blocks as programs

pytestmark = [pytest.mark.presto, pytest.mark.usefixtures('skip_source_check')]


def _line(handle: t.Any, statement: str) -> int:
    """Return the line of the declaring file holding the one graph body line that starts with `statement`."""
    source, first = inspect.getsourcelines(handle.function)
    (index,) = [index for index, line in enumerate(source) if line.strip().startswith(statement)]
    return first + index


def _template(handle: t.Any) -> GraphIR:
    """Compile a declaration into its template."""
    return _compile_blocks(handle.function)


def test_python_block_labels_carry_source_lines() -> None:
    """Each block names the graph body lines it runs; a single line renders without a range."""
    handle = programs.straight
    chart = to_mermaid(_template(handle))
    first = _line(handle, 'temporary:')
    last = _line(handle, 'prepared += temporary')
    final = _line(handle, 'EVENTS.append')
    assert chart.splitlines()[:6] == [
        'flowchart TD',
        '    in__value{{value}}',
        '    in__value -->|value| step_0',
        f'    step_0["python_block_0 (lines {first}-{last})"]',
        '    step_1["increment_1"]',
        f'    step_2["python_block_2 (line {final})"]',
    ]


@pytest.mark.parametrize(
    ('handle', 'present', 'absent'),
    [
        pytest.param(
            programs.straight,
            [
                'step_0 -->|prepared -> value| step_1',
                'step_0 -->|after| step_1',
                'step_1 -->|result -> result| step_2',
                'out__result[/result/]',
                'step_1 -->|result| out__result',
            ],
            [],
            id='straight',
        ),
        pytest.param(
            programs.grandparent,
            [
                'step_0["parent_0"]',
                'step_0 --> step_0__in__value',
                'step_0__step_2["parent_0/loop_2"]',
                'step_0__step_2__step_1__step_0["parent_0/loop_2/branch_1/child_0"]',
                'step_0__step_2__step_1__otherwise__step_0["parent_0/loop_2/branch_1/otherwise/increment_0"]',
                'step_0 -->|result| out__result',
            ],
            ['-.->', 'step_0__in__value{{value}}\n    step_0__in__value{{value}}'],
            id='nested',
        ),
        pytest.param(
            programs.two_arms,
            [
                'step_1["branch_1"]',
                'step_0 -->|python_block_condition_0 -> condition| step_1',
                'step_1__step_1["branch_1/increment_1"]',
                'step_1__otherwise__step_0["branch_1/otherwise/increment_0"]',
                'step_1 -->|result| out__result',
            ],
            ['-.->'],
            id='branch',
        ),
        pytest.param(
            programs.crossing_loop,
            [
                'step_1["loop_1"]',
                'step_1 --> step_1__in__value',
                'step_1__step_0["loop_1/increment_0"]',
                'step_1__step_0 -->|result -> value| step_1__step_1',
                'step_1 -->|value| out__result',
            ],
            ['-.->'],
            id='loop',
        ),
    ],
)
def test_renders_wirings(handle: t.Any, present: list[str], absent: list[str]) -> None:
    """Graphs render blocks, task calls, regions, and their wirings as Mermaid flowcharts."""
    chart = to_mermaid(_template(handle))
    assert chart.startswith('flowchart TD\n')
    for fragment in present:
        assert fragment in chart
    for fragment in absent:
        assert fragment not in chart


def test_nested_block_lines_point_into_the_declaring_body() -> None:
    """A block inside a loop body names its lines, including the loop condition it re-evaluates."""
    handle = programs.mixed
    chart = to_mermaid(_template(handle))
    condition = _line(handle, 'while check')
    iteration = _line(handle, "EVENTS.append(f'iteration")
    assert f'step_1__step_2["loop_1/python_block_2 (lines {condition}-{iteration})"]' in chart


def test_synthesized_assignments_take_their_expression_lines() -> None:
    """Argument and condition assignments the compiler adds name the lines of the expressions they bind."""
    handle = programs.call_arguments
    chart = to_mermaid(_template(handle))
    call = _line(handle, 'first = add_default')
    condition = _line(handle, 'if second > 0')
    assert f'step_0["python_block_0 (line {call})"]' in chart
    assert f'step_3["python_block_3 (line {condition})"]' in chart


def test_source_lines_roundtrip() -> None:
    """The source line range of a block survives storage."""
    template = _template(programs.straight)
    block = template.steps[0]
    assert isinstance(block, PythonBlock)
    assert block.source_lines is not None
    assert GraphIR.from_dict(template.to_dict()) == template


def test_stored_block_without_source_lines_renders_name() -> None:
    """A block stored before source lines existed loads without them and renders only its name."""
    data = _template(programs.straight).to_dict()
    for step in data['tasks']:
        step.pop('source_lines', None)
    restored = GraphIR.from_dict(data)
    block = restored.steps[0]
    assert isinstance(block, PythonBlock)
    assert block.source_lines is None
    assert '    step_0["python_block_0"]' in to_mermaid(restored).splitlines()


@pytest.mark.parametrize('lines', [[1], [1, 'two'], 'one', [1, True]])
def test_malformed_source_lines_rejected(lines: object) -> None:
    """A stored source line range must be two integer line numbers."""
    data = _template(programs.straight).to_dict()
    data['tasks'][0]['source_lines'] = lines
    with pytest.raises(GraphTypeCheckError, match='source line range'):
        GraphIR.from_dict(data)


def test_label_neutralizes_hostile_characters() -> None:
    """Quotes, pipes, and backslashes cannot break the Mermaid label syntax."""
    assert _label('say "hi" | now\\soon') == "say 'hi' / now\\\\soon"


def test_node_id_sanitizes_hostile_names() -> None:
    """Step names with punctuation collapse to safe Mermaid identifiers."""
    assert _node_id('a b', 'c.d-e') == 'a_b__c_d_e'
