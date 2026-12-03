###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# in the top-level directory of this distribution.                        #
###########################################################################
"""Tests for checkpoint-only ports and their provenance."""

import pickle
import typing as t

import pytest

from aiida import orm
from aiida.common.exceptions import GraphTypeCheckError, GraphValidationError
from aiida.engine import PortField, run_get_node
from tests.engine.processes.graphs.programs.durability import (
    Scratch,
    estimate,
    failing_workflow,
    implicit_promotion,
    invalid_checkpoint,
    launch_scratch,
    measure_buffer,
    prepare,
    report,
)

pytestmark = [pytest.mark.presto, pytest.mark.usefixtures('aiida_profile_clean')]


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
    from aiida.engine.processes.graphs.port_declarations import declaration_for_annotation
    from aiida.engine.processes.port_model import _port_durable

    assert _port_durable(float) is True
    assert _port_durable(range) is False
    assert _port_durable(Scratch) is False
    with pytest.raises(TypeError, match='durable=True'):
        _port_durable(t.Annotated[range, PortField(durable=True)])
    with pytest.raises(GraphTypeCheckError, match='durable=True'):
        declaration_for_annotation(t.Annotated[range, PortField(durable=True)])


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


def test_checkpoint_scalar_result_declaration() -> None:
    from aiida.engine import task
    from tests.engine.processes.graphs.programs.durability import scalar_success

    scalar = task(scalar_success)
    assert not scalar.spec().outputs['value'].durable
    assert not scalar.spec().outputs['value'].required


def test_checkpoint_scalar_ok_uses_checkpoint_channel() -> None:
    from tests.engine.processes.graphs.programs.durability import scalar_result_workflow

    outputs, node = run_get_node(scalar_result_workflow)
    assert node.is_finished_ok
    assert outputs['result'].value == 0.6
    producer = next(child for child in node.called if child.process_label == 'scalar_success')
    assert list(producer.outputs) == []


def test_checkpoint_graphs_are_not_cache_sources() -> None:
    from aiida.manage.caching import enable_caching

    with enable_caching():
        first, first_node = run_get_node(launch_scratch, bundle={'estimate': 6.0})
        second, second_node = run_get_node(launch_scratch, bundle={'estimate': 8.0})
    assert first['result'].value == 0.6
    assert second['result'].value == 0.8
    for node in (first_node, second_node):
        assert not node.base.caching.is_valid_cache
        assert not node.base.caching.is_created_from_cache
    _, node = run_get_node(report, seed=3.0)
    assert all(not child.base.caching.is_valid_cache for child in node.called)


@pytest.mark.parametrize('initial', [2.0, 0.0])
def test_loop_preserves_checkpoint_state(initial: float) -> None:
    from tests.engine.processes.graphs.programs.durability import checkpoint_loop

    outputs, node = run_get_node(checkpoint_loop, value=initial)
    assert node.is_finished_ok
    assert outputs['result'].value == 0.0


def test_checkpoint_result_error_does_not_require_success() -> None:
    from tests.engine.processes.graphs.programs.durability import recover_checkpoint_error

    outputs, node = run_get_node(recover_checkpoint_error)
    assert node.is_finished_ok
    assert outputs['result'].value == 1.0


def test_checkpoint_requiredness_is_logical() -> None:
    from tests.engine.processes.graphs.programs.durability import missing_checkpoint_output

    assert estimate._task_spec.result_declaration.required
    _, node = run_get_node(missing_checkpoint_output)
    (producer,) = node.called
    assert producer.is_excepted
    assert 'omitted required outputs' in producer.exception


def test_nullable_checkpoint_namespace_publishes_envelope(monkeypatch) -> None:
    from types import SimpleNamespace

    from aiida.engine.processes.graphs import _checkpoint_outputs
    from aiida.engine.processes.graphs.process import GraphProcess
    from aiida.engine.processes.ports import OutputPort, PortNamespace

    outputs = PortNamespace('outputs')
    outputs['value'] = PortNamespace('value', required=False)
    outputs['value']['sample'] = OutputPort('sample', valid_type=(float, type(None)), durable=False)
    published = []
    monkeypatch.setattr(_checkpoint_outputs, 'publish_outputs', lambda node, values: published.append(values))
    process = SimpleNamespace(output_ports=outputs, node=None)
    GraphProcess._store_outputs(process, {'value': None})
    assert published == [{}]


def test_graph_output_annotation_controls_boundary() -> None:
    from tests.engine.processes.graphs.programs.durability import forwarded_workflow

    outputs, node = run_get_node(forwarded_workflow, seed=6.0)
    assert node.is_finished_ok
    assert outputs['result'].value == 0.6
    forwarded = next(child for child in node.called if isinstance(child, orm.GraphNode))
    assert list(forwarded.outputs) == []
    assert list(forwarded.called[0].outputs) == ['result']


@pytest.mark.parametrize('annotation', [t.Optional[Scratch], Scratch | None])  # noqa: UP045 - exercise both union spellings
def test_optional_checkpoint_alias_preserves_durability(annotation: object) -> None:
    from aiida.engine.processes.graphs.port_declarations import declaration_for_annotation
    from aiida.engine.processes.port_model import _port_durable, _port_field

    assert _port_durable(annotation) is False
    assert _port_field(annotation).durable is False
    assert declaration_for_annotation(annotation).durable is False


def test_unconstrained_checkpoint_output_has_no_node_fallback() -> None:
    from aiida.engine.processes.graphs.tasks import _output_options

    options = _output_options(t.Annotated[t.Any, PortField(durable=False)])
    assert options['valid_type'] is None


@pytest.mark.parametrize('error_type', [pickle.UnpicklingError, EOFError, AttributeError, TypeError])
def test_checkpoint_read_wraps_restore_errors(monkeypatch, error_type) -> None:
    from aiida.common.exceptions import GraphRuntimeError
    from aiida.common.links import LinkType
    from aiida.engine.processes.graphs import _checkpoint_outputs

    owner = orm.GraphNode().store()
    child = orm.TaskNode()
    child.base.links.add_incoming(owner, link_type=LinkType.CALL, link_label='task')
    child.store()
    _checkpoint_outputs.publish_outputs(child, {'result': 1.0})

    def corrupt(_payload):
        raise error_type('invalid checkpoint payload')

    monkeypatch.setattr(_checkpoint_outputs, 'loads_unsafe', corrupt)
    with pytest.raises(GraphRuntimeError, match='cannot read checkpoint-only results'):
        _checkpoint_outputs.read_outputs(child)


def test_checkpoint_publication_failure_discards_payload(monkeypatch) -> None:
    from aiida.common.links import LinkType
    from aiida.engine.processes.graphs import _checkpoint_outputs

    owner = orm.GraphNode().store()
    child = orm.TaskNode()
    child.base.links.add_incoming(owner, link_type=LinkType.CALL, link_label='task')
    child.store()

    def fail_attribute(*_args):
        msg = 'cannot record digest'
        raise ValueError(msg)

    monkeypatch.setattr(type(child.base.attributes), 'set', fail_attribute)
    with pytest.raises(ValueError, match='cannot record digest'):
        _checkpoint_outputs.publish_outputs(child, {'result': 1.0})
    assert not list(owner.backend.checkpoint_store.iter_files(node_uuid=owner.uuid))
