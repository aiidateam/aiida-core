###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Real subprocess isolation hypothesis, not a claim that GraphRun uses it."""

import asyncio
import time
from contextvars import ContextVar

import psutil
import pytest

from aiida.engine._process_creation import check_process_creation
from aiida.manage import get_manager
from aiida.orm import Int, ProcessNode, QueryBuilder
from tests.engine.processes.graphs.block_isolation_probe import RemoteBlockError, run_block
from tests.engine.processes.graphs.programs import python_blocks as programs

pytestmark = pytest.mark.presto
CONTEXT: ContextVar[str] = ContextVar('isolation_probe', default='fresh-interpreter')


def _run(coroutine):
    return get_manager().get_runner().loop.run_until_complete(coroutine)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_blocking_helper_heartbeat_transport_and_context(tmp_path):
    path = tmp_path / 'started'
    shared = [1, 2]
    node = Int(7).store()
    programs.EVENTS.clear()
    token = CONTEXT.set('parent-only')

    async def probe():
        task = asyncio.create_task(
            run_block(
                source='import os, time\nfrom pathlib import Path\n'
                'from tests.engine.processes.graphs.test_block_isolation_probe import CONTEXT\n'
                "assert CONTEXT.get() == 'fresh-interpreter'\n"
                'assert values is alias\nassert node.value == 7\n'
                "EVENTS.append('child-only')\n"
                'Path(path).write_text(str(os.getpid()))\n'
                'time.sleep(0.3)\nvalues.append(node.value)\n',
                module=programs.__name__,
                inputs={'values': shared, 'alias': shared, 'node': node, 'path': str(path)},
                live=('values', 'alias', 'node', 'EVENTS'),
            )
        )
        beats = 0
        started = time.monotonic()
        try:
            while not task.done():
                await asyncio.sleep(0.01)
                if path.exists():
                    beats += 1
            result = await task
            return result, beats, time.monotonic() - started
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    try:
        result, beats, elapsed = _run(probe())
        assert beats >= 10
        outputs = result['outputs']
        assert outputs['values'] == [1, 2, 7]
        assert outputs['values'] is outputs['alias']
        assert outputs['node'].pk == node.pk
        assert outputs['node'].uuid == node.uuid
        assert outputs['EVENTS'] == ['child-only']
        assert programs.EVENTS == []
        assert shared == [1, 2]
        assert CONTEXT.get() == 'parent-only'
        assert not psutil.pid_exists(result['pid'])
        check_process_creation()
        print(f'ISOLATION pid={result["pid"]} heartbeat={beats} elapsed={elapsed:.3f}s aliases/ORM preserved; reaped')
    finally:
        CONTEXT.reset(token)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_cancel_terminates_and_reaps_block_interpreter(tmp_path):
    path = tmp_path / 'started'
    finished = tmp_path / 'finished'

    async def probe():
        task = asyncio.create_task(
            run_block(
                source='import os, time\nfrom pathlib import Path\n'
                'Path(path).write_text(str(os.getpid()))\ntime.sleep(30)\n'
                "Path(finished).write_text('must not finish')\n",
                module=programs.__name__,
                inputs={'path': str(path), 'finished': str(finished)},
                live=(),
            )
        )
        try:
            deadline = time.monotonic() + 15
            while not path.exists():
                if task.done():
                    await task
                assert time.monotonic() < deadline
                await asyncio.sleep(0.01)
            pid = int(path.read_text())
            assert psutil.pid_exists(pid)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not psutil.pid_exists(pid)
            assert not finished.exists()
            print(f'CANCEL pid={pid} terminated and reaped; no completion effect')
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    _run(probe())
    check_process_creation()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'source,message',
    [
        ("raise ValueError('helper failed')", 'ValueError: helper failed'),
        ('increment.run(value=1)', 'Unsupported hidden engine launch'),
    ],
)
def test_exception_traceback_and_hidden_launch_guard(source, message):
    before = QueryBuilder().append(ProcessNode).count()
    with pytest.raises(RemoteBlockError, match=message) as exception:
        _run(run_block(source=source, module=programs.__name__, inputs={}, live=()))
    assert '<isolated-python-block>' in str(exception.value)
    assert QueryBuilder().append(ProcessNode).count() == before
    check_process_creation()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_hidden_launch_at_module_import_rejected(tmp_path, monkeypatch):
    module_name = 'block_probe_hidden_import'
    (tmp_path / f'{module_name}.py').write_text(
        'from tests.engine.processes.graphs.programs.python_blocks import increment\nincrement.run(value=1)\n'
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    before = QueryBuilder().append(ProcessNode).count()
    with pytest.raises(RemoteBlockError, match='Unsupported hidden engine launch'):
        _run(run_block(source='', module=module_name, inputs={}, live=()))
    assert QueryBuilder().append(ProcessNode).count() == before
    check_process_creation()
