###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# in the top-level directory of this distribution.                        #
###########################################################################
"""Tests for checkpoint-only ports and their provenance."""

import typing as t

import pytest

from aiida import orm
from aiida.common.exceptions import GraphTypeCheckError, GraphValidationError
from aiida.engine import PortField, PortModel, graph, run_get_node, task

pytestmark = [pytest.mark.presto, pytest.mark.usefixtures('aiida_profile_clean')]

Scratch = t.Annotated[float, PortField(durable=False)]


@task
def estimate(seed: float) -> Scratch:
    return 2 * seed


@graph
def prepare(seed: float) -> Scratch:
    return estimate(seed=seed)


@task
def normalize(estimate: Scratch) -> float:
    return estimate / 10


class Report(PortModel):
    score: float


@graph
def report(seed: float) -> Report:
    scratch = prepare(seed=seed)
    score = normalize(estimate=scratch)
    return {'score': score}


@task
def durable_consumer(value: float) -> float:
    return value


@graph
def implicit_promotion(seed: float) -> float:
    scratch = prepare(seed=seed)
    return durable_consumer(value=scratch)


class CheckpointInputs(PortModel):
    estimate: Scratch


@graph
def launch_scratch(bundle: CheckpointInputs) -> float:
    return normalize(estimate=bundle.estimate)


class MixedOutputs(PortModel):
    buffer: t.Annotated[bytes, PortField(durable=False)]
    length: int


@task
def make_buffer() -> MixedOutputs:
    return MixedOutputs(buffer=b'checkpoint', length=10)


@task
def buffer_length(buffer: t.Annotated[bytes, PortField(durable=False)]) -> int:
    return len(buffer)


@graph
def measure_buffer() -> int:
    prepared = make_buffer()
    return buffer_length(buffer=prepared.buffer)


@task
def invalid_estimate() -> t.Annotated[orm.Float, PortField(durable=False)]:
    return orm.Float(6.0)


@graph
def invalid_checkpoint() -> float:
    scratch = invalid_estimate()
    return normalize(estimate=scratch)


@task
def fail_after_reading(value: Scratch) -> float:
    msg = f'cannot normalize {value}'
    raise RuntimeError(msg)


@graph
def failing_workflow(seed: float) -> float:
    scratch = estimate(seed=seed)
    return fail_after_reading(value=scratch)


def _flatten_called(node: orm.ProcessNode) -> dict[str, orm.ProcessNode]:
    """Map every descendant task and graph by process label."""
    seen = {node.process_label: node}
    for child in node.called:
        seen.update(_flatten_called(child))
    return seen


def test_checkpoint_only_provenance() -> None:
    outputs, node = run_get_node(report, seed=3.0)
    assert node.is_finished_ok
    assert outputs['score'].value == 0.6
    called = _flatten_called(node)
    producer, consumer = called['estimate'], called['normalize']
    assert producer.inputs.seed.uuid == node.inputs.graph_inputs.seed.uuid
    assert list(producer.outputs) == []
    assert list(consumer.inputs) == []
    assert outputs['score'].creator.uuid == consumer.uuid
    assert not producer.base.caching.is_valid_cache
    assert not consumer.base.caching.is_valid_cache
    assert not list(node.backend.checkpoint_store.iter_files(node_uuid=node.uuid))
    assert {row[0] for row in orm.QueryBuilder().append(orm.Float, project='attributes.value').all()} == {3.0, 0.6}


def test_checkpoint_only_boundary_rules() -> None:
    with pytest.raises(GraphTypeCheckError, match='checkpoint-only value to a durable port'):
        implicit_promotion.build()
    with pytest.raises(GraphValidationError, match='root graph outputs cannot be checkpoint-only'):
        run_get_node(prepare, seed=3.0)
    with pytest.raises(GraphValidationError, match='require a calling graph'):
        run_get_node(estimate, seed=3.0)


def test_checkpoint_only_graph_input_does_not_link_stored_node() -> None:
    original = orm.Float(6.0).store()
    outputs, node = run_get_node(launch_scratch, bundle={'estimate': original})
    assert node.is_finished_ok
    assert outputs['result'].value == 0.6
    # Only the graph declaration is a stored input; the checkpoint-only
    # `bundle.estimate` must not create a provenance link.
    assert list(node.inputs) == ['graph']
    assert list(node.called[0].inputs) == []
    assert orm.load_node(original.uuid).value == 6.0


def test_checkpoint_only_port_model_field_can_carry_bytes() -> None:
    outputs, node = run_get_node(measure_buffer)
    assert node.is_finished_ok
    assert outputs['result'].value == 10
    producer = next(child for child in node.called if child.process_label == 'make_buffer')
    assert list(producer.outputs) == ['length']
    assert producer.outputs.length.value == 10


def test_checkpoint_only_output_does_not_store_unstored_orm_node() -> None:
    _, node = run_get_node(invalid_checkpoint)
    (producer,) = node.called
    assert producer.is_excepted
    assert 'checkpoint-only port `result` cannot checkpoint a `Float`' in producer.exception
    assert not orm.QueryBuilder().append(orm.Float).count()
    assert not list(node.backend.checkpoint_store.iter_files(node_uuid=node.uuid))


def test_graph_failure_cleans_up_published_checkpoint_only_results() -> None:
    _, node = run_get_node(failing_workflow, seed=3.0)
    assert node.is_failed
    producer = next(child for child in node.called if child.process_label == 'estimate')
    consumer = next(child for child in node.called if child.process_label == 'fail_after_reading')
    assert producer.is_finished_ok
    assert 'cannot normalize 6.0' in consumer.exception
    assert not list(node.backend.checkpoint_store.iter_files(node_uuid=node.uuid))


def test_durability_inference_and_contradiction() -> None:
    """Storable types are durable, picklable-but-unstorable types are not, and `durable=True` contradicts."""
    from aiida.engine.processes.graphs.shapes import shape_for_annotation
    from aiida.engine.processes.port_model import _port_durable

    assert _port_durable(float) is True
    assert _port_durable(range) is False
    assert _port_durable(Scratch) is False
    with pytest.raises(TypeError, match='durable=True'):
        _port_durable(t.Annotated[range, PortField(durable=True)])
    with pytest.raises(GraphTypeCheckError, match='durable=True'):
        shape_for_annotation(t.Annotated[range, PortField(durable=True)])


@pytest.mark.requires_broker
def test_checkpoint_only_results_on_daemon(submit_and_await) -> None:
    from aiida.engine.processes.graphs.process import GraphProcess

    node = submit_and_await(GraphProcess, **report.get_launch_inputs(seed=3.0))
    assert node.is_finished_ok
    assert node.outputs.score.value == 0.6


def test_checkpoint_only_input_survives_checkpoint_roundtrip() -> None:
    """A checkpoint-only graph input round-trips through the pickle checkpoint without a link."""
    from aiida.engine.persistence import AiidaCheckpointPersister
    from aiida.engine.processes.graphs.process import GraphProcess

    original = orm.Float(6.0).store()
    process = GraphProcess(inputs=launch_scratch.get_launch_inputs(bundle={'estimate': original}))
    restored = None
    try:
        persister = AiidaCheckpointPersister()
        persister.save_checkpoint(process)
        process.close()
        restored = persister.load_checkpoint(process.pid).decode()
        assert isinstance(restored, GraphProcess)
        restored.execute()
        assert restored.node.is_finished_ok
        assert restored.outputs['result'].value == 0.6
        assert list(restored.node.inputs) == ['graph']
    finally:
        if restored is not None:
            restored.close()
        process.close()
