###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Build-time validation parity for block-compiled graphs.

Every statically detectable error for supported constructs must surface at build or
launch preparation, before any body execution or child dispatch. Failures that depend
on runtime values (untyped helper results, task execution outcomes) surface at runtime
instead; the allowed untyped-helper case and the cached-build reuse are covered by
`test_python_blocks.py`.
"""

import importlib
import sys
import textwrap

import pytest

from aiida.common.exceptions import GraphLanguageError, GraphTypeCheckError, GraphValidationError
from aiida.engine.processes.graphs import typecheck
from aiida.engine.processes.graphs.ir import GraphIR
from aiida.engine.processes.graphs.lowering import GraphHandle
from aiida.engine.processes.graphs.tasks import task
from aiida.orm import ProcessNode, QueryBuilder, TaskNode
from tests.engine.processes.graphs.programs import python_blocks as programs


@task(helper=True)
def parity_double(value: int) -> int:
    return value * 2


_TASK_PRELUDE = """from aiida.engine import task
from aiida.engine.processes.graphs.python_blocks import python_block_graph


@task
def increment(value: int) -> int:
    return value + 1

"""


def _write_module(tmp_path, monkeypatch, name, body):
    """Write an isolated graph module so its diagnostics stay scoped to one case."""
    (tmp_path / f'{name}.py').write_text(textwrap.dedent(body))
    monkeypatch.syspath_prepend(str(tmp_path))
    return importlib.import_module(name)


@pytest.fixture
def without_mypy(monkeypatch):
    """Make `mypy` unimportable so only tier-1 boundary checks run."""
    monkeypatch.setitem(sys.modules, 'mypy', None)
    typecheck._report_tier1_only.cache_clear()
    yield
    typecheck._report_tier1_only.cache_clear()


def test_branch_arm_output_type_gap_rejects_at_build(tmp_path, monkeypatch, without_mypy):
    module = _write_module(
        tmp_path,
        monkeypatch,
        'parity_branch_gap',
        _TASK_PRELUDE
        + """@task
def shout(value: int) -> str:
    return str(value)


@python_block_graph
def workflow(value: int) -> int:
    if value > 0:
        result = increment(value=value)
    else:
        result = shout(value=value)
    return result
""",
    )
    with pytest.raises(GraphTypeCheckError, match='graph output `result` has incompatible types'):
        module.workflow.validate()


def test_loop_carried_state_requires_pre_loop_binding(tmp_path, monkeypatch):
    module = _write_module(
        tmp_path,
        monkeypatch,
        'parity_loop_carried',
        _TASK_PRELUDE
        + """@python_block_graph
def workflow(value: int) -> int:
    while value > 0:
        value = increment(value=value)
        extra = value
    return extra
""",
    )
    with pytest.raises(GraphLanguageError, match='needs a binding before the loop'):
        module.workflow.build()


def test_subgraph_unknown_kwarg_rejects_at_build(tmp_path, monkeypatch):
    module = _write_module(
        tmp_path,
        monkeypatch,
        'parity_subgraph_kwarg',
        _TASK_PRELUDE
        + """@python_block_graph
def child(value: int) -> int:
    result = increment(value=value)
    return result


@python_block_graph
def workflow(value: int) -> int:
    result = child(value=value, bogus=1)
    return result
""",
    )
    with pytest.raises(GraphLanguageError, match="'bogus' is not an input of 'child'"):
        module.workflow.build()


def test_subgraph_input_type_mismatch_rejects_at_build(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, 'mypy', None)
    module = _write_module(
        tmp_path,
        monkeypatch,
        'parity_subgraph_types',
        _TASK_PRELUDE
        + """@python_block_graph
def child(value: int) -> int:
    result = increment(value=value)
    return result


@python_block_graph
def workflow(value: int) -> int:
    result = child(value='wrong')
    return result
""",
    )
    with pytest.raises(GraphTypeCheckError, match='incompatible'):
        module.workflow.build()


@pytest.mark.parametrize(
    ('name', 'call', 'message'),
    [
        ('positional_only', 'child(value=value)', 'by position only'),
        ('keyword_only', 'child(value, 2)', 'too many positional arguments'),
    ],
)
def test_subgraph_call_respects_parameter_forms(tmp_path, monkeypatch, name, call, message):
    monkeypatch.setitem(sys.modules, 'mypy', None)
    module = _write_module(
        tmp_path,
        monkeypatch,
        f'parity_parameter_forms_{name}',
        _TASK_PRELUDE
        + f"""@python_block_graph
def child(value: int, /, *, offset: int = 1) -> int:
    return increment(value=value + offset)


@python_block_graph
def workflow(value: int) -> int:
    return {call}
""",
    )
    with pytest.raises(GraphLanguageError, match=message):
        module.workflow.validate()


def test_recorded_returning_block_value_rejects_at_launch_prep(tmp_path, monkeypatch):
    module = _write_module(
        tmp_path,
        monkeypatch,
        'parity_block_return',
        _TASK_PRELUDE
        + """@python_block_graph
def workflow(value: int) -> int:
    first = increment(value=value)
    result: int = first + 1
    return result
""",
    )
    with pytest.raises(GraphLanguageError, match='task-created node'):
        module.workflow.get_launch_inputs(value=1)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_unknown_placement_rejects_before_dispatch():
    from aiida.engine import run

    before = QueryBuilder().append(ProcessNode).count()
    with pytest.raises(GraphValidationError, match='unknown placement'):
        run(programs.straight, value=1, runtime_config={'nope': {}})
    assert QueryBuilder().append(ProcessNode).count() == before
    assert QueryBuilder().append(TaskNode).count() == 0


@pytest.mark.usefixtures('aiida_profile_clean')
def test_non_mapping_placement_rejects_before_dispatch():
    from aiida.engine import run

    before = QueryBuilder().append(ProcessNode).count()
    with pytest.raises(GraphValidationError, match='expected a mapping'):
        run(programs.straight, value=1, runtime_config={'increment_1': []})
    assert QueryBuilder().append(ProcessNode).count() == before
    assert QueryBuilder().append(TaskNode).count() == 0


@pytest.mark.usefixtures('aiida_profile_clean')
def test_helper_placement_rejects_before_dispatch():
    from aiida.engine.processes.graphs.ir import HelperCall, StepId
    from aiida.engine.processes.graphs.port_declarations import PortNamespaceDeclaration
    from aiida.engine.processes.graphs.runtime_config import bind_runtime_config

    graph = GraphIR(
        steps=(HelperCall(id=StepId(0), name='double_0', spec=parity_double._task_spec),),
        input_declaration=PortNamespaceDeclaration(),
    )
    with pytest.raises(GraphValidationError, match='takes no inputs'):
        bind_runtime_config(graph, {'double_0': {}})


def test_stored_declaration_validates_at_construction():
    template = programs.straight.build()._template
    assert template is not None
    handle = GraphHandle(GraphIR.from_dict(template.to_dict()))
    assert handle.build() is handle
    assert handle.identifier == template.identifier

    bad_kind = dict(template.to_dict())
    bad_kind['tasks'][0]['kind'] = 'nope'
    with pytest.raises(GraphTypeCheckError, match='unsupported graph step kind'):
        GraphHandle(GraphIR.from_dict(bad_kind))

    bad_output = dict(template.to_dict())
    bad_output['outputs'] = {'result': {'step': 99, 'port': 'result'}}
    with pytest.raises(GraphTypeCheckError, match='malformed endpoint'):
        GraphHandle(GraphIR.from_dict(bad_output))
