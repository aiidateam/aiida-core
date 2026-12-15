###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Two-tier graph validation: tier-1 boundary checks always run; `mypy` is optional."""

import importlib
import logging
import sys
import textwrap
import time

import pytest

from aiida.common.exceptions import GraphLanguageError, GraphTypeCheckError
from aiida.engine.processes.graphs import typecheck
from aiida.engine.processes.graphs.python_blocks import PythonBlockGraphHandle

pytestmark = pytest.mark.presto

_PRELUDE = """from aiida.engine import task
from aiida.engine.processes.graphs.python_blocks import python_block_graph


@task
def increment(value: int) -> int:
    return value + 1

"""


def _write_module(tmp_path, monkeypatch, name, body):
    (tmp_path / f'{name}.py').write_text(textwrap.dedent(_PRELUDE + body))
    monkeypatch.syspath_prepend(str(tmp_path))
    return importlib.import_module(name)


@pytest.fixture
def without_mypy(monkeypatch):
    """Make `mypy` unimportable so tier-2 checking is skipped without a subprocess."""
    monkeypatch.setitem(sys.modules, 'mypy', None)
    typecheck._report_tier1_only.cache_clear()
    yield
    typecheck._report_tier1_only.cache_clear()


def test_tier1_builds_without_mypy_and_reports_once(tmp_path, monkeypatch, caplog, without_mypy):
    module = _write_module(
        tmp_path,
        monkeypatch,
        'typecheck_tier1_only',
        """@python_block_graph
def good(value: int) -> int:
    prepared: int = value * 2
    result = increment(value=prepared)
    return result
""",
    )
    other = PythonBlockGraphHandle(module.good.function)
    with caplog.at_level(logging.INFO, logger='aiida.engine.graphs.typecheck'):
        assert module.good.build() is module.good
        other.validate()
    reports = [record.getMessage() for record in caplog.records if record.name == 'aiida.engine.graphs.typecheck']
    assert reports == [
        'graph declarations are validated without static type checking because `mypy` is not installed; '
        'install `aiida-core[typecheck]` to enable it.'
    ]


def test_tier1_without_mypy_still_rejects_boundary_mismatch(tmp_path, monkeypatch, without_mypy):
    module = _write_module(
        tmp_path,
        monkeypatch,
        'typecheck_tier1_mismatch',
        """@python_block_graph
def workflow(value: int) -> str:
    result = increment(value=value)
    return result
""",
    )
    with pytest.raises(GraphTypeCheckError, match=r'graph output `result` has incompatible types'):
        module.workflow.validate()


def test_tier1_without_mypy_requires_annotations_at_boundary(tmp_path, monkeypatch, without_mypy):
    module = _write_module(
        tmp_path,
        monkeypatch,
        'typecheck_tier1_annotations',
        """@python_block_graph
def workflow(value: int) -> int:
    prepared = value * 2
    result = increment(value=prepared)
    return result
""",
    )
    with pytest.raises(GraphLanguageError, match='needs an explicit supported state annotation'):
        module.workflow.validate()


def test_tier1_without_mypy_strict_accepts_annotated(tmp_path, monkeypatch, without_mypy):
    module = _write_module(
        tmp_path,
        monkeypatch,
        'typecheck_tier1_strict',
        """@python_block_graph
def workflow(value: int) -> int:
    prepared: int = value * 2
    result = increment(value=prepared)
    return result
""",
    )
    assert module.workflow.build(strict=True) is module.workflow


def test_boundary_tier_builds_in_milliseconds(tmp_path, monkeypatch, without_mypy):
    module = _write_module(
        tmp_path,
        monkeypatch,
        'typecheck_tier1_timing',
        """@python_block_graph
def workflow(value: int) -> int:
    prepared: int = value * 2
    result = increment(value=prepared)
    return result
""",
    )
    start = time.monotonic()
    module.workflow.validate()
    # Measured about 6 ms; the bound only guards against an accidental checker run (seconds).
    assert time.monotonic() - start < 0.5


def test_checker_reports_wrong_task_argument(tmp_path, monkeypatch):
    pytest.importorskip('mypy')
    module = _write_module(
        tmp_path,
        monkeypatch,
        'typecheck_wrong_argument',
        """@python_block_graph
def workflow(value: int) -> int:
    result = increment(value=str(value))
    return result
""",
    )
    with pytest.raises(GraphTypeCheckError) as exception:
        module.workflow.validate()
    header, diagnostic, *_ = str(exception.value).splitlines()
    assert header.startswith('Python block validation failed: `mypy` on graph `typecheck_wrong_argument.workflow`')
    assert diagnostic.endswith('[arg-type]')
    assert str(exception.value).count('error:') == 1


def test_checker_underlines_wrong_operand(tmp_path, monkeypatch):
    pytest.importorskip('mypy')
    module = _write_module(
        tmp_path,
        monkeypatch,
        'typecheck_wrong_operand',
        """@python_block_graph
def workflow(value: int) -> int:
    prepared: int = value + 'bad'
    result = increment(value=prepared)
    return result
""",
    )
    with pytest.raises(GraphTypeCheckError) as exception:
        module.workflow.validate()
    _, diagnostic, source, underline = str(exception.value).splitlines()
    assert 'typecheck_wrong_operand.py:11:29: error: Unsupported operand types' in diagnostic
    assert diagnostic.endswith('[operator]')
    assert source == "    prepared: int = value + 'bad'"
    assert underline == ' ' * source.index("'bad'") + '^~~~~'


@pytest.mark.parametrize('line', [1, -1])
def test_diagnostic_without_coordinates_preserves_message(tmp_path, line):
    path = tmp_path / 'source.py'
    diagnostic = typecheck.Diagnostic(path, line, 'error', 'Example error', 'operator')
    location = f'{path}:1' if line > 0 else str(path)
    assert diagnostic.render(['    value + "bad"']) == f'{location}: error: Example error  [operator]'


def test_checker_reports_wrong_return(tmp_path, monkeypatch):
    pytest.importorskip('mypy')
    module = _write_module(
        tmp_path,
        monkeypatch,
        'typecheck_wrong_return',
        """@python_block_graph
def workflow(value: int) -> str:
    result = increment(value=value)
    return result
""",
    )
    with pytest.raises(GraphTypeCheckError, match=r'Incompatible return value type.*\[return-value\]'):
        module.workflow.validate()


def test_bad_graph_in_same_file_does_not_fail_good_one(tmp_path, monkeypatch):
    pytest.importorskip('mypy')
    module = _write_module(
        tmp_path,
        monkeypatch,
        'typecheck_scoped',
        """@python_block_graph
def good(value: int) -> int:
    result = increment(value=value)
    return result


@python_block_graph
def bad(value: int) -> int:
    result = increment(value=str(value))
    return result
""",
    )
    assert module.good.validate() is None
    with pytest.raises(GraphTypeCheckError, match='bad'):
        module.bad.validate()


def test_checker_missing_import_stays_fatal(tmp_path, monkeypatch):
    pytest.importorskip('mypy')
    module = _write_module(
        tmp_path,
        monkeypatch,
        'typecheck_missing_import',
        """import typing as t
if t.TYPE_CHECKING:
    import missing_typecheck_dependency


@python_block_graph
def workflow(value: int) -> int:
    prepared: int = missing_typecheck_dependency.prepare(value)
    result = increment(value=prepared)
    return result
""",
    )
    with pytest.raises(GraphTypeCheckError) as exception:
        module.workflow.validate()
    message = str(exception.value)
    assert 'could not check' in message
    assert 'Cannot find implementation' in message


def test_checker_misconfiguration_stays_fatal(tmp_path, monkeypatch):
    pytest.importorskip('mypy')
    module = _write_module(
        tmp_path,
        monkeypatch,
        'typecheck_misconfigured',
        """@python_block_graph
def workflow(value: int) -> int:
    result = increment(value=value)
    return result
""",
    )
    config = tmp_path / 'broken.ini'
    config.write_text('[mypy]\nplugins = missing_typecheck_plugin\n')
    with pytest.raises(GraphTypeCheckError) as exception:
        module.workflow.validate(config_file=config)
    message = str(exception.value)
    assert 'could not check' in message
    assert 'missing_typecheck_plugin' in message


def test_missing_config_file_is_rejected(tmp_path, monkeypatch):
    pytest.importorskip('mypy')
    module = _write_module(
        tmp_path,
        monkeypatch,
        'typecheck_missing_config',
        """@python_block_graph
def workflow(value: int) -> int:
    result = increment(value=value)
    return result
""",
    )
    with pytest.raises(GraphTypeCheckError, match=r'mypy configuration file .* does not exist'):
        module.workflow.validate(config_file=tmp_path / 'absent.ini')


def test_inference_avoids_annotations_at_boundary(tmp_path, monkeypatch):
    pytest.importorskip('mypy')
    module = _write_module(
        tmp_path,
        monkeypatch,
        'typecheck_inferred',
        """@python_block_graph
def workflow(value: int) -> int:
    prepared = value * 2
    result = increment(value=prepared)
    return result
""",
    )
    assert module.workflow.validate() is None
    assert module.workflow.build(strict=True) is module.workflow


def test_strict_rejects_unknown_static_type(tmp_path, monkeypatch):
    pytest.importorskip('mypy')
    module = _write_module(
        tmp_path,
        monkeypatch,
        'typecheck_strict_unknown',
        """def untyped_helper(value):
    return value


@python_block_graph
def workflow(value: int) -> int:
    mystery = untyped_helper(value)
    result = increment(value=mystery)
    return result
""",
    )
    assert module.workflow.validate() is None
    with pytest.raises(GraphTypeCheckError, match='an undeclared type cannot feed'):
        module.workflow.validate(strict=True)


def test_strict_rejects_conflicting_inferred_types(tmp_path, monkeypatch):
    pytest.importorskip('mypy')
    module = _write_module(
        tmp_path,
        monkeypatch,
        'typecheck_strict_conflict',
        """def untyped_helper(value):
    return value


@python_block_graph
def workflow(value: int) -> int:
    if value > 0:
        choice = 1
    else:
        choice = untyped_helper(value)
    result = increment(value=choice)
    return result
""",
    )
    assert module.workflow.validate() is None
    with pytest.raises(GraphTypeCheckError, match='an undeclared type cannot feed'):
        module.workflow.validate(strict=True)


def test_project_discovery_applies_to_graph_module(tmp_path, monkeypatch):
    pytest.importorskip('mypy')
    (tmp_path / 'mypy.ini').write_text('[mypy]\ndisallow_untyped_calls = True\n')
    module = _write_module(
        tmp_path,
        monkeypatch,
        'typecheck_discovered',
        """def untyped_helper(value):
    return value


@python_block_graph
def workflow(value: int) -> int:
    mystery = untyped_helper(value)
    result = increment(value=value)
    return result
""",
    )
    with pytest.raises(GraphTypeCheckError, match=r'Call to untyped function.*\[no-untyped-call\]'):
        module.workflow.validate()


def test_config_file_argument_overrides_discovery(tmp_path, monkeypatch):
    pytest.importorskip('mypy')
    (tmp_path / 'mypy.ini').write_text('[mypy]\ndisallow_untyped_calls = True\n')
    lenient = tmp_path / 'lenient.ini'
    lenient.write_text('[mypy]\n')
    module = _write_module(
        tmp_path,
        monkeypatch,
        'typecheck_override',
        """def untyped_helper(value):
    return value


@python_block_graph
def workflow(value: int) -> int:
    mystery = untyped_helper(value)
    result = increment(value=value)
    return result
""",
    )
    with pytest.raises(GraphTypeCheckError, match='no-untyped-call'):
        module.workflow.validate()
    assert module.workflow.validate(config_file=lenient) is None


def test_aiida_option_selects_config_file(tmp_path, monkeypatch):
    pytest.importorskip('mypy')
    from aiida.manage import configuration

    (tmp_path / 'mypy.ini').write_text('[mypy]\ndisallow_untyped_calls = True\n')
    lenient = tmp_path / 'lenient.ini'
    lenient.write_text('[mypy]\n')
    module = _write_module(
        tmp_path,
        monkeypatch,
        'typecheck_option',
        """def untyped_helper(value):
    return value


@python_block_graph
def workflow(value: int) -> int:
    mystery = untyped_helper(value)
    result = increment(value=value)
    return result
""",
    )
    get_option = configuration.get_config_option
    monkeypatch.setattr(
        configuration,
        'get_config_option',
        lambda name, *args, **kwargs: (
            str(lenient) if name == 'graphs.mypy_config' else get_option(name, *args, **kwargs)
        ),
    )
    assert module.workflow.validate() is None
