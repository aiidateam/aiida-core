###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Tests for the :mod:`aiida.orm.nodes.data.array.array` module."""

import numpy
import pytest

from aiida.common.warnings import AiidaDeprecationWarning
from aiida.orm import ArrayData, load_node


def test_read_stored():
    """Test reading an array from an ``ArrayData`` after storing and loading it."""
    array = numpy.array([1, 2, 3, 4, 5, 6, 7, 8, 9])
    node = ArrayData()
    node.set_array('array', array)

    assert numpy.array_equal(node.get_array('array'), array)

    node.store()
    assert numpy.array_equal(node.get_array('array'), array)

    loaded = load_node(node.uuid)
    assert numpy.array_equal(loaded.get_array('array'), array)


def test_constructor():
    """Test the various construction options."""
    node = ArrayData()
    assert node.get_arraynames() == []

    arrays = numpy.array([1, 2])
    node = ArrayData(arrays)
    assert node.get_arraynames() == [ArrayData.default_array_name]
    assert (node.get_array(ArrayData.default_array_name) == arrays).all()

    arrays = {'a': numpy.array([1, 2]), 'b': numpy.array([3, 4])}
    node = ArrayData(arrays)
    assert sorted(node.get_arraynames()) == ['a', 'b']
    assert (node.get_array('a') == arrays['a']).all()
    assert (node.get_array('b') == arrays['b']).all()


def test_get_array():
    """Test :meth:`aiida.orm.nodes.data.array.array.ArrayData:get_array`."""
    node = ArrayData()
    with pytest.raises(ValueError, match='`name` not specified but the node contains no arrays'):
        node.get_array()

    node = ArrayData({'a': numpy.array([]), 'b': numpy.array([])})
    with pytest.raises(ValueError, match='`name` not specified but the node contains multiple arrays'):
        node.get_array()

    node = ArrayData({'a': numpy.array([1, 2])})
    assert (node.get_array() == numpy.array([1, 2])).all()

    node = ArrayData(numpy.array([1, 2]))
    assert (node.get_array() == numpy.array([1, 2])).all()


def test_save_and_load_arrays():
    """Test :meth:`aiida.orm.ArrayData.save_arrays` and ``load_arrays``."""
    arrays = {
        'a': numpy.array([1, 2, 3]),
        'b': numpy.array([[1.0, 2.0], [3.0, 4.0]]),
    }

    with pytest.warns(AiidaDeprecationWarning, match='ArrayData.save_arrays'):
        serialized = ArrayData.save_arrays(arrays)
    assert set(serialized) == {'a', 'b'}
    assert all(isinstance(value, bytes) for value in serialized.values())

    with pytest.warns(AiidaDeprecationWarning, match='ArrayData.load_arrays'):
        deserialized = ArrayData.load_arrays(serialized)
    assert set(deserialized) == {'a', 'b'}
    assert numpy.array_equal(deserialized['a'], arrays['a'])
    assert numpy.array_equal(deserialized['b'], arrays['b'])


@pytest.mark.parametrize(
    ('array', 'expected'),
    (
        (numpy.array([[1.0, numpy.nan], [numpy.inf, -numpy.inf]]), [[1.0, None], [None, None]]),
        (numpy.array([1, 2, 3]), [1, 2, 3]),
        (numpy.array([True, False]), [True, False]),
        (numpy.array(['a', 'b']), ['a', 'b']),
        (numpy.array([[b'5', b'hello']]), [['5', 'hello']]),
    ),
)
def test_prepare_json_dtypes(array, expected):
    """Test ``ArrayData._prepare_json`` for supported numpy dtypes."""
    import json

    node = ArrayData({'arr': array})
    raw, _ = node._prepare_json(comments=False)
    data = json.loads(raw.decode('utf-8'))
    assert data['arr'] == expected


@pytest.mark.parametrize(
    'array',
    (
        numpy.array([b'\xff\xfe']),
        numpy.array([1 + 2j, 3 + 4j]),
    ),
)
def test_prepare_json_unsupported_dtypes(array):
    """Test ``ArrayData._prepare_json`` raises ``TypeError`` for unsupported dtypes."""
    node = ArrayData({'arr': array})
    with pytest.raises(TypeError, match='cannot be serialized to JSON'):
        node._prepare_json(comments=False)
