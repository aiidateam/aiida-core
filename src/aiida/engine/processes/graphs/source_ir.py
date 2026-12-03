###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Typed source statements and expressions, before scheduling and wiring."""

from __future__ import annotations

import typing as t
from dataclasses import dataclass

from aiida.engine.processes.graphs.expressions import (
    BooleanOperator,
    ComparisonOperator,
    Comprehension,
    FormatValue,
    Literal,
    MemberAccess,
    MemberCall,
    UnaryOperator,
)

if t.TYPE_CHECKING:
    import ast

    from aiida.engine.processes.graphs.expressions import BinaryOperator
    from aiida.engine.processes.graphs.ir import GraphIR, TaskIR
    from aiida.engine.processes.graphs.shapes import LeafType, ValueType


@dataclass(frozen=True, kw_only=True)
class BindingReference:
    """Read a name available in the current block."""

    name: str
    value_type: ValueType


@dataclass(frozen=True, kw_only=True)
class FieldSelection:
    """Select a field without placing its producer yet."""

    parent: Expression
    field: str
    port: str
    value_type: ValueType


@dataclass(frozen=True, kw_only=True)
class PythonOperation:
    """A Python operation whose operands may contain declared process calls."""

    operator: BinaryOperator
    left: Expression
    right: Expression
    value_type: LeafType


@dataclass(frozen=True, kw_only=True)
class PythonUnaryOperation:
    """A unary sign whose operand may contain a declared process call."""

    operator: UnaryOperator
    operand: Expression
    value_type: LeafType


@dataclass(frozen=True, kw_only=True)
class PythonComparison:
    """An eager comparison whose operands may contain declared process calls."""

    operator: ComparisonOperator
    left: Expression
    right: Expression
    value_type: LeafType


@dataclass(frozen=True, kw_only=True)
class PythonComparisonChain:
    """Comparisons whose operands after the second are deferred."""

    operations: tuple[ComparisonOperator, ...]
    operands: tuple[Expression, ...]
    value_type: LeafType


@dataclass(frozen=True, kw_only=True)
class PythonNot:
    """A boolean negation whose operand may contain a declared process call."""

    operand: Expression
    value_type: LeafType


@dataclass(frozen=True, kw_only=True)
class PythonBoolean:
    """A short-circuit boolean operation with a pure deferred right side."""

    operator: BooleanOperator
    left: Expression
    right: Expression
    value_type: LeafType


@dataclass(frozen=True, kw_only=True)
class PythonConditional:
    """A ternary with a possibly impure condition and pure deferred branches."""

    condition: Expression
    body: Expression
    orelse: Expression
    value_type: LeafType


@dataclass(frozen=True, kw_only=True)
class LocalBinding:
    """A comprehension variable, not a graph wire."""

    slot: str
    value_type: LeafType


@dataclass(frozen=True, kw_only=True)
class BoundComprehension:
    """A comprehension with its result type inferred at the source."""

    body: Comprehension[Expression]
    value_type: LeafType


@dataclass(frozen=True, kw_only=True)
class BoundApplication:
    """An eager registered operation with a checked result type."""

    name: str
    operands: tuple[Expression, ...]
    value_type: LeafType


@dataclass(frozen=True, kw_only=True)
class InputBinding:
    """Supply an expression, a literal mapping, or an explicitly omitted input."""

    path: str
    value: Expression | dict[str, object] | None


@dataclass(frozen=True, kw_only=True)
class After:
    """An ordering argument, distinct from a value that travels through a port."""

    source: ast.expr
    predecessor: Expression


@dataclass(frozen=True, kw_only=True)
class ProcessCallExpression:
    """A resolved call whose arguments may contain inline operations or other calls."""

    name: str
    target: TaskIR | GraphIR
    arguments: tuple[InputBinding | After, ...]
    value_type: ValueType


Expression: t.TypeAlias = (
    Literal
    | BindingReference
    | FieldSelection
    | PythonOperation
    | PythonUnaryOperation
    | PythonComparison
    | PythonComparisonChain
    | PythonNot
    | PythonBoolean
    | PythonConditional
    | BoundApplication
    | BoundComprehension
    | LocalBinding
    | FormatValue['Expression']
    | MemberCall['Expression']
    | MemberAccess['Expression']
    | ProcessCallExpression
)


@dataclass(frozen=True, kw_only=True)
class Assignment:
    """Bind the result of one expression to names in the current block."""

    targets: tuple[str, ...]
    value: Expression
