"""Test the caching functionality for a :class:`aiida.engine.processes.process.Process`."""

import pytest

from aiida.engine import Process, calcfunction, run
from aiida.manage import enable_caching
from aiida.orm import CalcJobNode, DataDict, DataList, Int


class NestedOutputsProcess(Process):
    """Process with dynamic nested output namespace."""

    _node_class = CalcJobNode

    @classmethod
    def define(cls, spec):
        super().define(spec)
        spec.input('a')
        spec.output_namespace('nested', dynamic=True)

    async def run(self):
        self.out('nested', {'a': self.inputs.a + 2})


def test_caching_nested_output_namespace():
    """Test that caching from a process with a nested output namespace works."""
    _, node_original = run.get_node(NestedOutputsProcess, a=Int(1))
    assert not node_original.base.caching.is_created_from_cache

    with enable_caching():
        _, node_clone = run.get_node(NestedOutputsProcess, a=Int(1))

    assert node_clone.base.caching.is_created_from_cache
    assert node_clone.base.caching.get_cache_source() == node_original.uuid

    outputs = node_clone.base.links.get_outgoing().nested()
    assert list(outputs.keys()) == ['nested']
    assert list(outputs['nested'].keys()) == ['a']
    assert isinstance(outputs['nested']['a'], Int)


@calcfunction
def _create_container_for_cache_test() -> dict[str, DataList | Int]:
    return {'tree': DataList([DataDict({'value': Int(1)}), Int(2)]), 'plain': Int(3)}


@calcfunction
def _first_dict_value_for_cache_test(container: DataDict) -> Int:
    return Int(next(iter(container.values())).value)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_process_cache_clones_container_output_tree():
    """Replay clones each output root once and recreates the member provenance."""
    from aiida.common.links import LinkType

    with enable_caching():
        original, source = _create_container_for_cache_test.run_get_node()
        result, cached = _create_container_for_cache_test.run_get_node()

    assert cached.base.caching.get_cache_source() == source.uuid
    assert set(result) == {'tree', 'plain'}
    tree = result['tree']
    assert (tree[0]['value'].value, tree[1].value, result['plain'].value) == (1, 2, 3)
    assert cached.outputs.tree.uuid == tree.uuid
    assert cached.outputs.plain.uuid == result['plain'].uuid

    nodes = (tree, tree[0], tree[0]['value'], tree[1], result['plain'])
    outgoing = cached.base.links.get_outgoing(link_type=LinkType.CREATE).all()
    assert sorted(entry.node.uuid for entry in outgoing) == sorted(node.uuid for node in nodes)
    assert all(node.creator.uuid == cached.uuid for node in nodes)
    assert {node.uuid for node in nodes}.isdisjoint(
        entry.node.uuid for entry in source.base.links.get_outgoing(link_type=LinkType.CREATE)
    )
    assert tree.uuid != original['tree'].uuid


@pytest.mark.usefixtures('aiida_profile_clean')
def test_process_cache_skips_container_output_without_recorded_hash():
    """A container whose membership hash was invalidated cannot be replayed."""
    with enable_caching():
        original = _create_container_for_cache_test()
        original['tree'].base.caching.clear_hash()
        result, calc = _create_container_for_cache_test.run_get_node()

    assert calc.base.caching.get_cache_source() is None
    assert result['tree'][0]['value'].value == 1


@pytest.mark.usefixtures('aiida_profile_clean')
def test_process_cache_reuses_equivalent_container_inputs():
    """Distinct container and member UUIDs do not prevent a cache hit."""
    first = DataDict({'a': Int(1), 'b': Int(2)})
    second = first.clone()

    with enable_caching():
        _, original = _first_dict_value_for_cache_test.run_get_node(first)
        result, cached = _first_dict_value_for_cache_test.run_get_node(second)

    assert cached.base.caching.get_cache_source() == original.uuid
    assert result.value == 1
    assert cached.inputs.container.uuid == second.uuid
    assert {entry.node.uuid for entry in cached.base.links.get_incoming()} == {
        second.uuid,
        second['a'].uuid,
        second['b'].uuid,
    }


@pytest.mark.usefixtures('aiida_profile_clean')
def test_process_cache_does_not_equate_dict_input_orders():
    """Calculations can observe dictionary insertion order."""
    with enable_caching():
        assert _first_dict_value_for_cache_test(DataDict({'a': Int(1), 'b': Int(2)})).value == 1
        result, calc = _first_dict_value_for_cache_test.run_get_node(DataDict({'b': Int(2), 'a': Int(1)}))

    assert calc.base.caching.get_cache_source() is None
    assert result.value == 2
