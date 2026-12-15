###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Boundary parity of block-compiled graphs: callees, ports, outputs, and parameters."""

import typing as t

import pytest

from aiida.calculations.arithmetic.add import ArithmeticAddCalculation
from aiida.common.exceptions import GraphLanguageError
from aiida.common.links import LinkType
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.ir import GraphIR, TaskCall
from aiida.engine.processes.graphs.python_blocks import PythonBlockGraphHandle
from tests.engine.processes.graphs.programs import boundaries as programs

pytestmark = pytest.mark.presto


@pytest.fixture(autouse=True)
def skip_source_check(monkeypatch):
    """Skip the mypy pass of `build`, which costs seconds per handle and is not under test here.

    `test_programs_type_check` runs the real check once on a fresh handle so the program module stays well-typed.
    """
    monkeypatch.setattr(PythonBlockGraphHandle, '_check_source', lambda self: None)


def _ir(handle: PythonBlockGraphHandle[t.Any, t.Any]) -> GraphIR:
    """Return the privately cached template of a built handle for white-box assertions."""
    template = handle.build()._template
    assert template is not None
    return template


def test_programs_type_check(monkeypatch):
    monkeypatch.undo()
    PythonBlockGraphHandle(programs.workchain_sum.function).validate()


def test_process_class_tasks_compile_to_task_calls():
    graph = _ir(programs.calcjob_recognized)
    assert [(step.kind, step.spec.process_class) for step in graph.steps if isinstance(step, TaskCall)] == [
        ('process', ArithmeticAddCalculation),
        ('process', programs.AddWorkChain),
    ]
    assert len(graph.steps) == 2


def test_docstring_compiles_to_no_block():
    """`calcjob_recognized` opens with a docstring, which documents the graph and runs as no step."""
    assert [step.kind for step in _ir(programs.calcjob_recognized).steps] == ['process', 'process']


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'handle,inputs,expected',
    [
        pytest.param(programs.workchain_sum, {'x': 2, 'y': 3}, 8, id='workchain'),
        pytest.param(programs.module_qualified, {'value': 2}, 3, id='module-qualified'),
    ],
)
def test_boundary_runs_and_returns_task_node(handle, inputs, expected):
    outputs, node = run_get_node(handle, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    calls = node.base.links.get_outgoing(link_type=LinkType.CALL).all_nodes()
    assert len(calls) == 1
    assert outputs['result'].pk in {output.pk for output in calls[0].base.links.get_outgoing().all_nodes()}


@pytest.mark.parametrize(
    'name,message',
    [
        pytest.param('nested_qualified', 'tracked calls must be top-level assignments', id='nested-qualified'),
        pytest.param(
            'aliased_handle', r'`python_blocks.increment` refers to a task or graph outside a call', id='alias'
        ),
        pytest.param(
            'handle_method', r'`python_blocks.increment` refers to a task or graph outside a call', id='method'
        ),
        pytest.param('positional_process', r'`add_chain` takes named inputs only', id='positional-process'),
        pytest.param(
            'unknown_process_input', r'`z` is not an input of `add_chain`; declared inputs: x, y', id='unknown'
        ),
        pytest.param('missing_process_input', r'`add_chain` is missing required inputs: y', id='missing'),
        pytest.param('calcjob_in_condition', 'tracked calls must be top-level assignments', id='condition'),
    ],
)
def test_tracked_callee_misuse_rejects_at_build(name, message):
    with pytest.raises(GraphLanguageError, match=message):
        getattr(programs, name).build()
