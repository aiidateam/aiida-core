###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Regression tests for recovery around CalcJob upload."""

from pathlib import Path

import pytest

from aiida import orm
from aiida.calculations.arithmetic.add import ArithmeticAddCalculation
from aiida.common.datastructures import CalcJobState
from aiida.engine.processes.calcjobs import tasks
from aiida.engine.processes.greenback import ensure_portal


@pytest.mark.requires_broker
@pytest.mark.parametrize('cut', ['after_upload', 'after_outputs'])
def test_permanent_upload_checkpoint(aiida_code_installed, aiida_manager, cut):
    """Recover a CalcJob when UNSTASHING is saved before the upload output checkpoint."""
    code = aiida_code_installed(default_calc_job_plugin='core.arithmetic.add')
    runner = aiida_manager.get_runner()
    process = runner.instantiate_process(ArithmeticAddCalculation, code=code, x=orm.Int(1), y=orm.Int(2))

    async def replay():
        await ensure_portal()
        for _ in range(40):
            if isinstance(process._state, tasks.Waiting) and process._state._command == tasks.UPLOAD_COMMAND:
                break
            assert not process.has_terminated()
            await process.step()
        else:
            pytest.fail('Did not reach upload')

        await process._state.execute()
        assert process.node.get_state() == CalcJobState.UNSTASHING
        assert 'remote_folder' not in process.node.outputs
        remote = Path(process.node.get_remote_workdir())
        assert remote.is_dir()

        remote_uuid = None
        if cut == 'after_outputs':
            # Model worker loss after link storage but before the next checkpoint is saved.
            process.update_outputs()
            remote_uuid = process.node.outputs.remote_folder.uuid

        process_id = process.pid
        process.close()
        restored = runner.persister.load_checkpoint(process_id).decode()
        try:
            await restored.step_until_terminated()
            assert restored.node.is_finished_ok
            assert restored.outputs['sum'].value == 3
            remote_folder = restored.node.outputs.remote_folder
            assert restored.outputs['remote_folder'].uuid == remote_folder.uuid
            assert remote_folder.get_remote_path() == restored.node.get_remote_workdir()
            assert len(restored.node.base.links.get_outgoing(link_label_filter='remote_folder').all()) == 1
            if remote_uuid is not None:
                assert remote_folder.uuid == remote_uuid
            assert remote.is_dir()
        finally:
            restored.close()

    try:
        runner.run_until_complete(replay())
    finally:
        process.close()
