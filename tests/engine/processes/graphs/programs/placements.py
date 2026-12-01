###########################################################################
# Copyright (c), The AIIDA team. All rights reserved.                     #
# This file is part of the AIIDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Postfix call modifiers shared by the graph behavior suites."""

from aiida.engine.processes.graphs.lowering import graph, task
from tests.engine.processes.graphs.programs import tasks
from tests.engine.processes.graphs.programs.calls import chain
from tests.engine.processes.graphs.programs.results import divide
from tests.engine.processes.graphs.programs.tasks import (
    add,
    arithmetic_pair,
    is_positive,
    multiply,
)


@graph
def named(x: int, y: int, z: int) -> int:
    """Name two placements explicitly instead of numbering them."""
    first = add(x=x, y=y).alias('scf')
    return add(x=first, y=z).alias('nscf')


@graph
def mixed(x: int, y: int) -> int:
    """Mix bare calls with one explicitly named placement."""
    first = add(x=x, y=y)
    scaled = multiply(x=first, y=y).alias('scaled')
    return add(x=first, y=scaled)


@graph
def dotted_named(x: int, y: int) -> int:
    """Name a module-qualified call after its arguments."""
    return tasks.add(x=x, y=y).alias('through_module')


@graph
def unpack_named(value: int) -> int:
    """Name an unpacked multi-output placement."""
    total, product = arithmetic_pair(x=value, y=2).alias('arith')
    return add(x=total, y=product)


@graph
def graph_named(x: int, y: int, z: int) -> int:
    """Name a nested graph placement."""
    inner = chain(x=x, y=y).alias('stage')
    return add(x=inner, y=z)


@graph
def return_named(x: int, y: int) -> int:
    """Name the placement a bare return calls."""
    return add(x=x, y=y).alias('only')


@graph
def partial_named(x: int, y: int, z: int) -> int:
    """Name placements made through a binding."""
    configured = partial(add, y=y)  # noqa: F821 - the bare `partial` intrinsic is reserved
    first = configured(x=x).alias('first_add')
    second = configured(x=z).alias('second_add')
    return add(x=first, y=second)


@graph
def alias_in_branch(x: int, y: int, flag: bool) -> int:
    """Name a placement inside one branch arm; arms scope names independently."""
    if flag:
        out = add(x=x, y=y).alias('arm_add')
    else:
        out = add(x=x, y=1)
    return out


@graph
def alias_in_loop(x: int, y: int) -> int:
    """Name the placement a loop body repeats."""
    total = x
    while is_positive(value=total):
        total = add(x=total, y=y).alias('step')
    return total


@task
def fallback() -> float:
    """Recover from a declared failure with a neutral value."""
    return 0.0


@graph
def handled(numerator: float, denominator: float) -> float:
    """Capture both arms of a declared failure explicitly."""
    value, error = divide(numerator=numerator, denominator=denominator).catch()
    if error is None:
        return value
    return fallback()


@graph
def named_catch(numerator: float, denominator: float) -> float:
    """Name and capture the same placement."""
    value, error = divide(numerator=numerator, denominator=denominator).alias('div').catch()
    if error is None:
        return value
    return fallback()


@graph
def legacy_unpack(numerator: float, denominator: float) -> float:
    """Unpack both arms without `.catch()`; the legacy form keeps working."""
    value, error = divide(numerator=numerator, denominator=denominator)
    if error is None:
        return value
    return fallback()


# rejected at lowering: explicit names cannot repeat.
@graph
def duplicate_alias(x: int, y: int) -> int:
    """Repeat one explicit name; pick another name instead."""
    first = add(x=x, y=y).alias('same')
    second = add(x=first, y=y).alias('same')
    return add(x=first, y=second)


# rejected at lowering: a bare call cannot reuse an explicit name.
@graph
def bare_reuse(x: int, y: int) -> int:
    """Number onto an explicit name; name the call explicitly too instead."""
    first = add(x=x, y=y).alias('add')
    return add(x=first, y=y)


# rejected at lowering: one placement takes one name.
@graph
def double_alias(x: int, y: int) -> int:
    """Name one placement twice; name it once instead."""
    return add(x=x, y=y).alias('first').alias('second')


# rejected at lowering: modifiers follow the call.
@graph
def prefix_alias(x: int, y: int) -> int:
    """Name the declaration before calling it; modify the call instead."""
    return add.alias('scf')(x=x, y=y)


# rejected at lowering: modifiers follow the call.
@graph
def prefix_catch(numerator: float, denominator: float) -> float:
    """Capture on the declaration before calling it; modify the call instead."""
    value, error = divide.catch()(numerator=numerator, denominator=denominator)
    if error is None:
        return value
    return fallback()


# rejected at lowering: aliases name calls, not declarations.
@graph
def bare_decl_alias(x: int, y: int) -> int:
    """Alias a declaration without calling it; call it first instead."""
    return add.alias('scf')


# rejected at lowering: aliases take one non-empty string.
@graph
def empty_alias(x: int, y: int) -> int:
    """Pass an empty alias; pass a name instead."""
    return add(x=x, y=y).alias('')


# rejected at lowering: aliases take one non-empty string.
@graph
def literal_alias(x: int, y: int) -> int:
    """Pass a non-string alias; pass a name instead."""
    return add(x=x, y=y).alias(12)


# rejected at lowering: only declared failures capture.
@graph
def catch_plain(value: int) -> int:
    """Capture a task without declared failures; unpack without `.catch()` instead."""
    first, second = arithmetic_pair(x=value, y=2).catch()
    return add(x=first, y=second)


# rejected at lowering: graphs handle their own failures.
@graph
def catch_graph(x: int, y: int) -> int:
    """Capture a nested graph; handle failures inside the graph instead."""
    value, error = chain(x=x, y=y).catch()
    return add(x=value, y=error)


# rejected at lowering: `.catch()` unpacks into exactly two names.
@graph
def catch_single(numerator: float, denominator: float) -> float:
    """Capture into one name; unpack both arms instead."""
    value = divide(numerator=numerator, denominator=denominator).catch()
    return value


# rejected at lowering: `.catch()` unpacks into exactly two names.
@graph
def return_catch(numerator: float, denominator: float) -> float:
    """Return a capture; unpack both arms instead."""
    return divide(numerator=numerator, denominator=denominator).catch()


# rejected at lowering: declared failures are captured once.
@graph
def double_catch(numerator: float, denominator: float) -> float:
    """Capture twice; capture once instead."""
    value, error = divide(numerator=numerator, denominator=denominator).catch().catch()
    if error is None:
        return value
    return fallback()


# rejected at lowering: modifiers apply to calls, not wires.
@graph
def wire_alias(x: int, y: int) -> int:
    """Modify a wire; call the task first instead."""
    first = add(x=x, y=y)
    return first.alias('renamed')


# rejected at lowering: modifiers apply to calls, not bindings.
@graph
def binding_attr_alias(x: int, y: int) -> int:
    """Modify a binding without calling it; call it first instead."""
    configured = partial(add, y=y)  # noqa: F821 - the bare `partial` intrinsic is reserved
    return configured.alias('renamed')
