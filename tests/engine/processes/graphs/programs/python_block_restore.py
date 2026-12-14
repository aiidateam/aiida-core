###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Fresh-interpreter checkpoint MWE; run with an explicitly isolated profile.

uv run python -m tests.engine.processes.graphs.programs.python_block_restore \
    PROFILE save|resume DIRECTORY block|task|child|iteration

The save phase exits immediately after committing the selected checkpoint.
The resume phase restores every unfinished graph from its own saved checkpoint;
it is local runner recovery, not daemon restart or exactly-once execution.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from aiida import load_profile
from aiida.common.lang import override
from aiida.common.links import LinkType
from aiida.engine import Process
from aiida.engine.persistence import AiidaCheckpointPersister
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.engine.processes.persistence import CheckpointPayload
from aiida.manage import get_manager
from aiida.orm import GraphNode, TaskNode, load_node
from tests.engine.processes.graphs.programs.python_blocks import durable_parent


def _children(node):
    return node.base.links.get_outgoing(node_class=GraphNode, link_type=LinkType.CALL).all_nodes()


def _tasks(children):
    return [
        entry.pk
        for graph in children
        for entry in graph.base.links.get_outgoing(node_class=TaskNode, link_type=LinkType.CALL).all_nodes()
    ]


def _save(folder: Path, position: str) -> None:
    runner = get_manager().get_runner()
    effects_path = folder / 'effects.txt'
    root_process = runner.instantiate_process(durable_parent, value=1, path=str(effects_path))

    class CheckpointObserver(AiidaCheckpointPersister):
        @override
        def save_checkpoint(self, process: Process, tag: str | None = None) -> CheckpointPayload:
            payload = super().save_checkpoint(process, tag)
            if not isinstance(process, GraphProcess):
                return payload
            effects = effects_path.read_text().splitlines() if effects_path.exists() else []
            child = process.node.pk != root_process.node.pk
            state = process._run_state.to_dict()
            reached = {
                'block': child and len(state['passed']) == 1 and not state['done'],
                'task': child and bool(state['done']),
                'child': not child and effects == ['child-start', 'child-end'],
                'iteration': not child and effects == ['child-start', 'child-end', 'iteration-end'],
            }[position]
            if reached:
                children = _children(root_process.node)
                manifest = {
                    'root': root_process.pid,
                    'children': [entry.pk for entry in children],
                    'tasks': _tasks(children),
                    'effects': effects,
                    'position': position,
                }
                (folder / 'manifest.json').write_text(json.dumps(manifest))
                print(f'SAVED {manifest}', flush=True)
                os._exit(0)
            return payload

    # Observe the real engine persistence path; dispatch and stepping are unchanged.
    runner._persister = CheckpointObserver()
    root_process.execute()
    raise RuntimeError('requested checkpoint position was not reached')


def _restore(folder: Path) -> None:
    persister = AiidaCheckpointPersister()
    runner = get_manager().get_runner()
    manifest = json.loads((folder / 'manifest.json').read_text())
    root = load_node(manifest['root'])
    assert root.pk is not None
    for pk in [*manifest['children'], manifest['root']]:
        node = load_node(pk)
        if not node.is_terminated:
            restored = persister.load_checkpoint(pk).decode()
            assert isinstance(restored, GraphProcess)
            runner.schedule(restored)
    runner.run_until_complete(runner.get_process_future(root.pk))
    assert root.is_finished_ok
    assert root.outputs.result.value == 7
    children = _children(root)
    assert {entry.pk for entry in children} >= set(manifest['children'])
    tasks = _tasks(children)
    assert len(tasks) == 2
    assert set(tasks) >= set(manifest['tasks'])
    assert (folder / 'effects.txt').read_text().splitlines() == ['child-start', 'child-end', 'iteration-end'] * 2
    print(f'RESTORED result=7 children={[entry.pk for entry in children]} tasks={tasks} effects=6')


def main() -> None:
    """Save or restore one isolated graph tree, reporting the preserved identities."""
    profile, mode, directory, position = sys.argv[1:]
    load_profile(profile)
    folder = Path(directory)
    folder.mkdir(exist_ok=True)
    if mode == 'save':
        _save(folder, position)
    else:
        _restore(folder)


if __name__ == '__main__':
    main()
