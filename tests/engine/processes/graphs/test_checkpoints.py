###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Graph checkpoints of branch arm and loop iteration runs."""

import pytest

from aiida.common.links import LinkType
from aiida.common.processes import ProcessState
from aiida.engine import GraphHandle
from aiida.engine.persistence import AiidaCheckpointPersister
from aiida.engine.processes.graphs.ir import BranchControl, GraphIR, LoopControl
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.engine.processes.graphs.run import GraphRun, InstanceKey
from aiida.engine.processes.states import Continue
from aiida.orm import Int
from tests.engine.processes.graphs.programs import branches, loops

pytestmark = pytest.mark.presto


CREATED, RUNNING, FINISHED = (ProcessState.CREATED, ProcessState.RUNNING, ProcessState.FINISHED)


def _path(*states: ProcessState) -> list[tuple[ProcessState | None, ProcessState]]:
    """Return the `(from_state, to_state)` transitions of a process entering `states` in order."""
    return list(zip((None, *states), states))


def _record_transitions(monkeypatch) -> list[tuple[GraphProcess, ProcessState | None, ProcessState]]:
    """Record every state transition of every `GraphProcess` as `(process, from_state, to_state)`."""
    entered = []
    on_entered = GraphProcess.on_entered

    def record(process, from_state):
        entered.append((process, None if from_state is None else from_state.LABEL, process.state))
        return on_entered(process, from_state)

    monkeypatch.setattr(GraphProcess, 'on_entered', record)
    return entered


def _iteration(index: int, *names: str) -> set[InstanceKey]:
    """Return the instance keys of tasks of one `countdown` loop iteration."""
    loop = loops.countdown.build().step('loop_1')
    assert isinstance(loop, LoopControl)
    return {((loop.id, index), (loop.body.step(name).id, 0)) for name in names}


@pytest.mark.usefixtures('aiida_profile_clean')
def test_loop_checkpoints_hold_only_the_current_iteration(runner, monkeypatch) -> None:
    """Each checkpoint holds the running iteration's calls; finished iterations leave only their count and state."""
    entered = _record_transitions(monkeypatch)
    saved = []
    persister = AiidaCheckpointPersister()
    save_checkpoint = persister.save_checkpoint

    def record(process, *args, **kwargs):
        if isinstance(process, GraphProcess) and process._run_state.done:
            state = process._run_state.to_dict()
            saved.append(({key for key, _ in state['done']}, state['iterations']))
        return save_checkpoint(process, *args, **kwargs)

    monkeypatch.setattr(persister, 'save_checkpoint', record)
    monkeypatch.setattr(runner, '_persister', persister)
    process = GraphProcess(inputs=loops.countdown.get_launch_inputs(value=3, condition=True), runner=runner)
    try:
        process.execute()
        assert process.node.is_finished_ok
        assert saved == [
            (_iteration(0, 'decrement'), {'0': 1}),
            (_iteration(0, 'decrement', 'is_positive'), {'0': 1}),
            (_iteration(1, 'decrement'), {'0': 2}),
            (_iteration(1, 'decrement', 'is_positive'), {'0': 2}),
            (_iteration(2, 'decrement'), {'0': 3}),
            (_iteration(2, 'decrement', 'is_positive'), {'0': 3}),
        ]
        assert [(source, target) for owner, source, target in entered if owner is process] == _path(
            CREATED, RUNNING, *[RUNNING] * 6, FINISHED
        )
        calls = {link.link_label: link.node for link in process.node.base.links.get_outgoing(link_type=LinkType.CALL)}
        loop = loops.countdown.build().step('loop_1')
        assert isinstance(loop, LoopControl)
        assert process._run_state.to_dict() == {
            'version': '0.1',
            'instances': {},
            'passed': {
                '0': {
                    'value': calls['loop_1_iteration_2__decrement'].outputs.result,
                    'condition': calls['loop_1_iteration_2__is_positive'].outputs.result,
                }
            },
            'iterations': {'0': 3},
            'bodies': {},
            'dispatched': [],
            'done': [],
            'call_labels': [
                (
                    f'loop_1_iteration_{index}__{name}',
                    ((loop.id, index), (loop.body.step(name).id, 0)),
                    f'step `{name}` in iteration {index} of loop `loop_1`',
                )
                for index in range(3)
                for name in ('decrement', 'is_positive')
            ],
        }
    finally:
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_resume_mid_iteration_does_not_repeat_task() -> None:
    """A checkpoint inside the second iteration resumes there; no task of either iteration runs again."""
    process = GraphProcess(inputs=loops.countdown.get_launch_inputs(value=3, condition=True))
    restored = None
    try:
        for _ in range(3):
            assert isinstance(process._do_step(), Continue)
        state = process._run_state.to_dict()
        assert {key for key, _ in state['done']} == _iteration(1, 'decrement')
        carried = process.node.base.links.get_outgoing(link_label_filter='loop_1_iteration_0__decrement').one().node
        assert state['bodies']['0']['given']['value'] == carried.outputs.result
        persister = AiidaCheckpointPersister()
        persister.save_checkpoint(process)
        process.close()
        restored = persister.load_checkpoint(process.pid).decode()
        assert restored._run_state.to_dict() == state
        restored.execute()
        assert restored.outputs['result'].value == 0
        labels = restored.node.base.links.get_outgoing(link_type=LinkType.CALL).all_link_labels()
        assert sorted(labels) == [
            f'loop_1_iteration_{index}__{name}' for index in range(3) for name in ('decrement', 'is_positive')
        ]
        resumed = restored.node.base.links.get_outgoing(link_label_filter='loop_1_iteration_1__decrement').one().node
        assert [pk for key, pk in state['done'] if key in _iteration(1, 'decrement')] == [resumed.pk]
    finally:
        if restored is not None:
            restored.close()
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(('condition', 'arm'), [(True, 'body'), (False, 'otherwise')])
def test_branch_arm_run_roundtrips(condition: bool, arm: str) -> None:
    """A checkpoint inside a branch arm records the taken arm, so the restored run continues in it."""
    template = branches.external_choice.build()
    state = GraphRun(template, given={'value': Int(2), 'condition': condition})
    label = 'branch_1__if__add' if condition else 'branch_1__else__add'
    assert [start.call_link_label for start in state.step().starts] == [label]
    saved = state.to_dict()
    assert saved['bodies']['0']['arm'] == arm
    restored = GraphRun.from_dict(template, state.given, saved)
    (control,) = template.steps
    assert restored.bodies[control.id].graph is getattr(control, arm)
    assert restored.to_dict() == saved


@pytest.mark.usefixtures('aiida_profile_clean')
def test_resume_mid_arm_does_not_repeat_task() -> None:
    """A checkpoint between two call sites of one arm resumes in that arm; the first call site does not run again."""
    process = GraphProcess(inputs=branches.two_statement_arms.get_launch_inputs(value=2, refine=True))
    restored = None
    try:
        assert isinstance(process._do_step(), Continue)
        state = process._run_state.to_dict()
        branch = branches.two_statement_arms.build().step('branch_1')
        assert isinstance(branch, BranchControl)
        first = ((branch.id, 0), (branch.body.step('add').id, 0))
        assert {key for key, _ in state['done']} == {first}
        assert state['bodies']['0']['arm'] == 'body'
        persister = AiidaCheckpointPersister()
        persister.save_checkpoint(process)
        process.close()
        restored = persister.load_checkpoint(process.pid).decode()
        assert restored._run_state.to_dict() == state
        restored.execute()
        assert restored.outputs['result'].value == 13
        links = restored.node.base.links.get_outgoing(link_type=LinkType.CALL)
        assert sorted(links.all_link_labels()) == ['branch_1__if__add', 'branch_1__if__add_2']
        resumed = restored.node.base.links.get_outgoing(link_label_filter='branch_1__if__add').one().node
        assert [pk for key, pk in state['done'] if key == first] == [resumed.pk]
    finally:
        if restored is not None:
            restored.close()
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'label'),
    [
        pytest.param(loops.countdown_call, 'loop_2_initial__is_positive', id='implicit'),
        pytest.param(loops.countdown_call_with_alias, 'start_check', id='explicit'),
    ],
)
def test_initial_predicate_label_roundtrips(declaration: GraphHandle, label: str) -> None:
    template = GraphIR.from_dict(declaration.build().to_dict())
    state = GraphRun(template, given={'value': Int(2)})
    assert [start.call_link_label for start in state.step().starts] == [label]
    saved = state.to_dict()
    restored = GraphRun.from_dict(template, state.given, saved)
    assert restored.to_dict() == saved
    assert restored.call_link_label(template.steps[0].id) == label
