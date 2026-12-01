###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Typed collection element contracts for graph inputs.

`list[T]` and `dict[str, T]` annotations carry their member contract in
`LeafShape.element`, so later inline forms (indexing, slices, comprehensions)
read one static contract instead of re-parsing annotations at each use.
"""

import json

import pytest

from aiida.engine.processes.graphs.shapes import LeafShape, dump_shape, load_shape, shape_for_annotation

pytestmark = pytest.mark.presto


def test_list_element_contract() -> None:
    """A `list[int]` annotation records its member type without changing its container type."""
    shape = shape_for_annotation(list[int])
    assert isinstance(shape, LeafShape)
    assert shape.types == (list,)
    assert shape.element == LeafShape(types=(int,))


def test_dict_element_contract() -> None:
    """A `dict[str, int]` annotation records its value type."""
    shape = shape_for_annotation(dict[str, int])
    assert isinstance(shape, LeafShape)
    assert shape.types == (dict,)
    assert shape.element == LeafShape(types=(int,))


def test_bare_containers_carry_no_element() -> None:
    """Bare `list`/`dict` stay untyped, so member-sensitive forms keep rejecting them."""
    assert shape_for_annotation(list).element is None  # type: ignore[arg-type]
    assert shape_for_annotation(dict).element is None  # type: ignore[arg-type]


def test_element_survives_json_roundtrip() -> None:
    """Stored templates keep the member contract through a JSON round trip."""
    for annotation in (list[int], dict[str, float]):
        shape = shape_for_annotation(annotation)
        rebuilt = load_shape(json.loads(json.dumps(dump_shape(shape))))
        assert rebuilt == shape
