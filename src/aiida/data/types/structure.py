###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Crystal structures."""

from __future__ import annotations

import typing as t

import numpy as np

from aiida.common.constants import elements
from aiida.common.exceptions import DataMigrationError, ValidationError
from aiida.data.data import Data, check
from aiida.data.fields import Attribute, File, NpyCodec, attribute, file, stored_property
from aiida.data.migrations import RawContent, migration

__all__ = ('StructureData',)

_SYMBOLS: t.Final = frozenset(element['symbol'] for element in elements.values())
_MASSES: t.Final = {element['symbol']: element['mass'] for element in elements.values()}
# The tolerances of the v2 ``StructureData`` when comparing masses and weights.
_MASS_THRESHOLD: t.Final = 1.0e-3
_WEIGHT_THRESHOLD: t.Final = 1.0e-6


def _to_cell(value: t.Any) -> list[list[float]]:
    rows = [[float(component) for component in row] for row in np.asarray(value, dtype=float).tolist()]
    if len(rows) != 3 or any(len(row) != 3 for row in rows):
        msg = f'a cell has three vectors of three components, got {np.shape(value)}'
        raise ValueError(msg)
    return rows


def _to_pbc(value: t.Any) -> list[bool]:
    flags = list(value)
    if len(flags) != 3 or not all(isinstance(flag, (bool, np.bool_)) for flag in flags):
        msg = f'periodic boundary conditions are three booleans, got {value!r}'
        raise ValueError(msg)
    return [bool(flag) for flag in flags]


def _to_positions(value: t.Any) -> np.ndarray:
    positions = np.array(value, dtype=float)
    if positions.size == 0:
        return positions.reshape(0, 3)
    if positions.ndim != 2 or positions.shape[1] != 3:
        msg = f'positions are rows of three coordinates, got shape {positions.shape}'
        raise ValueError(msg)
    return positions


class StructureData(Data, schema_version=1):
    """A periodic or open structure of atoms: a cell, its periodicity, and one chemical symbol and position per site.

    Positions are Cartesian, in Ångström, and stored as a ``.npy`` file.
    """

    cell: Attribute[list[list[float]]] = attribute(
        default_factory=lambda: [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]],
        coerce=_to_cell,
        doc='The three cell vectors, as rows, in Ångström.',
    )
    pbc: Attribute[list[bool]] = attribute(
        default_factory=lambda: [True, True, True],
        coerce=_to_pbc,
        doc='Whether the structure is periodic along each cell vector.',
    )
    symbols: Attribute[list[str]] = attribute(
        default_factory=list, coerce=list, doc='The chemical symbol of each site.'
    )
    positions: File[np.ndarray] = file(
        default_factory=lambda: np.zeros((0, 3)),
        coerce=_to_positions,
        doc='The Cartesian position of each site, in Ångström.',
    )

    @stored_property
    def natoms(self) -> int:
        """The number of sites."""
        return len(self.symbols)

    @stored_property
    def formula(self) -> str:
        """The chemical formula, with symbols in order of first appearance and counts of more than one."""
        counts: dict[str, int] = {}
        for symbol in self.symbols:
            counts[symbol] = counts.get(symbol, 0) + 1
        return ''.join(f'{symbol}{count if count > 1 else ""}' for symbol, count in counts.items())

    @property
    def volume(self) -> float:
        """The volume of the cell, in cubic Ångström."""
        return abs(float(np.linalg.det(np.asarray(self.cell))))

    def append_atom(self, symbol: str, position: t.Any) -> None:
        """Add a site to a draft."""
        self.symbols = [*self.symbols, symbol]
        self.positions = np.vstack([self.positions, _to_positions([position])])

    @check
    def _check_sites(self) -> None:
        unknown = sorted(set(self.symbols) - _SYMBOLS)
        if unknown:
            msg = f'unknown chemical symbols: {unknown}'
            raise ValidationError(msg)
        if len(self.positions) != len(self.symbols):
            msg = f'there must be one position per symbol: {len(self.positions)} positions, {len(self.symbols)} symbols'
            raise ValidationError(msg)

    @migration(from_version=0)
    @staticmethod
    def _from_v0(content: RawContent) -> None:
        """Migrate the v2 layout: ``pbc1`` to ``pbc3``, and sites referring to kinds.

        Kinds that this layout cannot represent are refused rather than simplified: alloys and vacancies, masses that
        are not the element's, and kind names that differ from the symbol (as used to tell magnetic sites apart).
        """
        content.attributes['pbc'] = [content.drop_attribute(f'pbc{index}') for index in (1, 2, 3)]
        kinds = {kind['name']: kind for kind in content.drop_attribute('kinds')}
        symbols, positions = [], []
        for site in content.drop_attribute('sites'):
            kind = kinds[site['kind_name']]
            if len(kind['symbols']) != 1 or abs(kind['weights'][0] - 1.0) > _WEIGHT_THRESHOLD:
                msg = f'kind `{kind["name"]}` is an alloy or has vacancies, which this layout cannot represent'
                raise DataMigrationError(msg)
            symbol = kind['symbols'][0]
            if kind['name'] != symbol:
                msg = f'kind `{kind["name"]}` is named differently from its symbol `{symbol}`; the name would be lost'
                raise DataMigrationError(msg)
            if abs(kind['mass'] - _MASSES[symbol]) > _MASS_THRESHOLD:
                msg = f'kind `{kind["name"]}` has a custom mass {kind["mass"]}, which this layout cannot represent'
                raise DataMigrationError(msg)
            symbols.append(symbol)
            positions.append(site['position'])
        content.attributes['symbols'] = symbols
        content.files['positions'] = NpyCodec().encode(_to_positions(positions))
