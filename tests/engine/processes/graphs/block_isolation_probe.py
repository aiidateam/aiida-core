###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Executable subprocess hypothesis, deliberately not integrated into GraphRun."""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from aiida.engine import _checkpoint_pickle
from aiida.engine._process_creation import python_block_scope
from aiida.engine.processes.persistence import CheckpointPayload
from aiida.manage import get_manager, load_profile


class RemoteBlockError(RuntimeError):
    """A block failed in the probe interpreter; its traceback is in the message."""


async def run_block(*, source: str, module: str, inputs: dict[str, object], live: tuple[str, ...]) -> CheckpointPayload:
    """Run one isolated block, terminating and reaping its interpreter on cancellation.

    This probe uses trusted checkpoint transport, not a persistent execution format.
    The caller must have a loaded profile. Module globals/ContextVars are not copied.
    """
    profile = get_manager().get_profile()
    assert profile is not None
    request = CheckpointPayload({'source': source, 'module': module, 'inputs': inputs, 'live': live})
    with TemporaryDirectory(prefix='aiida-block-probe-') as directory:
        request_path = Path(directory) / 'request.pkl'
        result_path = Path(directory) / 'result.pkl'
        request_path.write_bytes(_checkpoint_pickle.dumps(request))
        environment = dict(os.environ)
        environment['PYTHONPATH'] = os.pathsep.join(sys.path)
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            '-m',
            __name__,
            profile.name,
            str(request_path),
            str(result_path),
            env=environment,
            start_new_session=True,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await process.communicate()
            if process.returncode != 0:
                msg = f'Isolated block interpreter {process.pid} failed:\n{stderr.decode()}'
                raise RemoteBlockError(msg)
            return _checkpoint_pickle.loads_unsafe(result_path.read_bytes())
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=5)
                except TimeoutError:
                    process.kill()
                    await process.wait()


def _execute_request(profile_name: str, request_path: Path, result_path: Path) -> None:
    load_profile(profile_name)
    # Enter before unpickling/importing user modules, not just before exec.
    with python_block_scope('isolated-probe'):
        request = _checkpoint_pickle.loads_unsafe(request_path.read_bytes())
        namespace = dict(vars(importlib.import_module(request['module'])))
        namespace.update(request['inputs'])
        exec(compile(request['source'], '<isolated-python-block>', 'exec'), namespace)
        result = CheckpointPayload({'outputs': {name: namespace[name] for name in request['live']}, 'pid': os.getpid()})
        result_path.write_bytes(_checkpoint_pickle.dumps(result))


if __name__ == '__main__':
    _execute_request(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]))
