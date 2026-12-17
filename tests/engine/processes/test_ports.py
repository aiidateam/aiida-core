###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Tests for runtime preparation of `aiida.engine.processes.ports`."""

import typing as t

import pytest

from aiida import orm
from aiida.common.extendeddicts import AttributesFrozendict
from aiida.engine import PortModel
from aiida.engine.processes.ports import InputPort, PortNamespace
from aiida.engine.processes.process_spec import ProcessSpec

pytestmark = pytest.mark.presto


def test_prepare_keeps_plain_values() -> None:
    """Values matching the declared runtime type pass through preparation."""
    port = InputPort('count', valid_type=int)
    assert port.prepare(2).runtime == 2


@pytest.mark.usefixtures('aiida_profile_clean')
def test_prepare_leaves_untyped_ports_plain() -> None:
    """Declared-but-untyped ports pass values through; validation decides later."""
    untyped = InputPort('anything')
    assert untyped.prepare(2).runtime == 2
    namespace = PortNamespace('values', dynamic=True)
    assert namespace.prepare({'extra': 3}).runtime['extra'] == 3


@pytest.mark.usefixtures('aiida_profile_clean')
def test_prepare_unwraps_matching_nodes() -> None:
    """Nodes convertible to the declared runtime type arrive as plain values."""
    port = InputPort('count', valid_type=int)
    assert port.prepare(orm.Int(2)).runtime == 2


@pytest.mark.usefixtures('aiida_profile_clean')
def test_prepare_keeps_nodes_for_node_ports() -> None:
    """Nodes matching a node-typed port are preserved for provenance."""
    port = InputPort('count', valid_type=orm.Int)
    node: orm.Int = orm.Int(2)
    resolved = port.prepare(node)
    assert resolved.runtime is node
    assert resolved.sources is node


@pytest.mark.usefixtures('aiida_profile_clean')
def test_prepare_keeps_unconvertible_values_for_validation() -> None:
    """Unconvertible values pass through preparation and fail validation."""
    port = InputPort('count', valid_type=int)
    node: orm.Str = orm.Str('wrong')
    assert port.prepare(node).runtime is node
    assert port.validate(node) is not None


@pytest.mark.usefixtures('aiida_profile_clean')
def test_namespace_prepare_returns_new_mapping() -> None:
    """Namespace preparation adapts leaves without changing the supplied mapping."""
    namespace = PortNamespace('values')
    namespace['count'] = InputPort('count', valid_type=int)
    node: orm.Int = orm.Int(2)
    mapping: dict[str, object] = {'count': node}
    prepared = namespace.prepare(mapping)
    assert isinstance(prepared.runtime, AttributesFrozendict)
    assert prepared.runtime['count'] == 2
    assert prepared.sources['count'] is node
    assert mapping == {'count': node}


@pytest.mark.usefixtures('aiida_profile_clean')
def test_prepare_reports_converted_sources() -> None:
    """Converted values source from themselves; supplied nodes source from themselves."""
    port = InputPort('count', valid_type=int)
    node: orm.Int = orm.Int(2)
    resolved = port.prepare(node)
    assert resolved.runtime == 2
    assert resolved.sources is node


@pytest.mark.usefixtures('aiida_profile_clean')
def test_serialize_converts_dynamic_leaves() -> None:
    """Undeclared values serialize to nodes for provenance."""
    namespace = PortNamespace('values', valid_type=int, dynamic=True)
    serialized = namespace.serialize({'extra': 3})
    assert isinstance(serialized['extra'], orm.Int)


def test_unspecified_compares_by_identity() -> None:
    """The `UNSPECIFIED` singleton compares by identity and survives copies."""
    import copy
    import pickle

    from aiida.engine.processes.generic.ports import UNSPECIFIED

    assert UNSPECIFIED
    assert UNSPECIFIED != ()
    assert copy.copy(UNSPECIFIED) is UNSPECIFIED
    assert copy.deepcopy(UNSPECIFIED) is UNSPECIFIED
    assert pickle.loads(pickle.dumps(UNSPECIFIED)) is UNSPECIFIED
    assert repr(UNSPECIFIED) == 'UNSPECIFIED'


@pytest.mark.usefixtures('aiida_profile_clean')
def test_namespace_prepare_rejects_non_mapping() -> None:
    """Namespace preparation fails loudly on non-mapping inputs."""
    namespace = PortNamespace('values')
    with pytest.raises(TypeError, match='instead of a dictionary'):
        namespace.prepare(2)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_namespace_serialize_rejects_non_mapping() -> None:
    """Namespace serialization fails loudly on non-mapping inputs."""
    namespace = PortNamespace('values')
    with pytest.raises(TypeError, match='instead of a dictionary'):
        namespace.serialize(2)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_namespace_serialize_passes_through_none_leaves() -> None:
    """Dynamic `None` leaves serialize as `None` without node conversion."""
    namespace = PortNamespace('values', dynamic=True)
    assert namespace.serialize({'nothing': None}) == {'nothing': None}


@pytest.mark.usefixtures('aiida_profile_clean')
def test_optional_port_widens_valid_type_with_none() -> None:
    """Non-required ports accept `None` alongside the declared type."""
    port = InputPort('count', valid_type=int, required=False)
    assert type(None) in port.valid_type


@pytest.mark.usefixtures('aiida_profile_clean')
def test_namespace_validate_accepts_empty_inputs() -> None:
    """`None`, `UNSPECIFIED`, and `()` all validate as an empty namespace."""
    from aiida.engine.processes.generic.ports import UNSPECIFIED

    namespace = PortNamespace('values')
    assert namespace.validate(None) is None
    assert namespace.validate(UNSPECIFIED) is None
    assert namespace.validate(()) is None


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('direction', ['input', 'output'])
def test_nested_container_valid_type(direction: str) -> None:
    """Named ports check nested members and report the offending key and index."""
    spec = ProcessSpec()
    declare, namespace = (spec.input, spec.inputs) if direction == 'input' else (spec.output, spec.outputs)
    declare('batches', valid_type=orm.DataDict[orm.DataList[orm.Int | orm.Float]])

    good = orm.DataDict({'batch.1': orm.DataList([orm.Int(1), orm.Float(2.0)]), 'empty': orm.DataList()})
    bad = orm.DataDict({'batch.1': orm.DataList([orm.Int(1), orm.Str('wrong')])})
    if direction == 'input':
        prepared = spec.inputs.prepare({'batches': good})
        assert prepared.runtime['batches'] is good
        assert prepared.sources['batches'] is good

    assert namespace.validate({'batches': good}) is None
    assert namespace.validate({'batches': orm.load_node(good.store().pk)}) is None
    error = namespace.validate({'batches': bad})
    assert error is not None
    assert "batches['batch.1'][1]" in str(error)
    assert 'got Str' in str(error)


def test_container_valid_type_rejects_non_node_members() -> None:
    """A malformed member declaration fails when the port is defined."""
    with pytest.raises(TypeError, match='container member types must be Data classes'):
        InputPort('batches', valid_type=orm.DataDict[orm.DataList[int]])


class _ListBatch(PortModel):
    values: orm.DataList[orm.Int]


class _DictBatch(PortModel):
    values: orm.DataDict[orm.Int]


class _NativeMemberBatch(PortModel):
    values: orm.DataList[int]  # type: ignore[type-var]


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'model, container, good, bad, error',
    [
        pytest.param(
            _ListBatch,
            orm.DataList,
            lambda: orm.DataList([orm.Int(1)]),
            lambda: orm.DataList([orm.Str('x')]),
            "Error occurred validating port 'inputs.batch.values': values[0]: expected Int, got Str",
            id='data-list',
        ),
        pytest.param(
            _DictBatch,
            orm.DataDict,
            lambda: orm.DataDict({'a': orm.Int(1)}),
            lambda: orm.DataDict({'a': orm.Str('x')}),
            "Error occurred validating port 'inputs.batch.values': values['a']: expected Int, got Str",
            id='data-dict',
        ),
    ],
)
def test_typed_container_model_field_checks_members(
    model: type[PortModel],
    container: type[orm.Data],
    good: t.Callable[[], orm.Data],
    bad: t.Callable[[], orm.Data],
    error: str,
) -> None:
    """A model field typed as a parameterized ORM container declares its outer class and checks its members."""
    spec = ProcessSpec()
    spec.input_namespace_from('batch', model)
    outputs = ProcessSpec()
    outputs.outputs_from(model)
    assert (spec.inputs['batch']['values'].valid_type, outputs.outputs['values'].valid_type) == (
        (container,),
        (container,),
    )
    assert spec.inputs.validate({'batch': {'values': good()}}) is None
    assert str(spec.inputs.validate({'batch': {'values': bad()}})) == error


def test_typed_container_model_field_rejects_native_members() -> None:
    """A model field typed as an ORM container of plain Python members cannot be stored."""
    with pytest.raises(TypeError) as excinfo:
        ProcessSpec().input_namespace_from('batch', _NativeMemberBatch)
    assert str(excinfo.value) == (
        'model field `values` with type `DataList` cannot be stored in provenance; use a storable type instead.'
    )


def test_parametrized_valid_type_rejected() -> None:
    """Unrelated parametrized generics cannot declare port types."""
    with pytest.raises(TypeError, match='must be plain classes'):
        InputPort('x', valid_type=list[int])


# Both union spellings are pinned: `X | Y` and `Union[X, Y]` reach ports from user code.
@pytest.mark.parametrize('union', [orm.Int | orm.Float, t.Union[orm.Int, orm.Float]])  # noqa: UP007
def test_union_valid_type_expands(union: t.Any) -> None:
    """A union declares its members, like the equivalent tuple of plain classes."""
    assert InputPort('x', valid_type=union).valid_type == (orm.Int, orm.Float)
