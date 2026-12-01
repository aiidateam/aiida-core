###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Partial input bindings shared by the graph behavior suites."""

from aiida.engine.processes.graphs.lowering import graph
from tests.engine.processes.graphs.programs import tasks
from tests.engine.processes.graphs.programs.port_models import AddBundle, Configuration
from tests.engine.processes.graphs.programs.tasks import add, is_positive, prepare, read_nested_count


def plain_add(x: int, y: int) -> int:
    """Add without a task decorator; graphs only bind registered tasks."""
    return x + y


@graph
def bound_add(x: int, y: int, z: int) -> int:
    """Fix one input of a task once and reuse the binding twice."""
    configured = partial(add, y=y)  # noqa: F821 - the bare `partial` intrinsic is reserved
    first = configured(x=x)
    second = configured(x=z)
    return add(x=first, y=second)


@graph
def positional_open(x: int, y: int) -> int:
    """Bind positionally through the declaration order of the open inputs."""
    configured = partial(add, y=y)  # noqa: F821 - the bare `partial` intrinsic is reserved
    return configured(x)


@graph
def inline_binding(x: int, y: int) -> int:
    """Nest a binding inline at its only use."""
    return partial(add, y=y)(x=x)  # noqa: F821 - the bare `partial` intrinsic is reserved


@graph
def composed_binding(x: int, y: int, z: int) -> int:
    """Compose bindings, fixing the remaining inputs in stages."""
    base = partial(add, y=y)  # noqa: F821 - the bare `partial` intrinsic is reserved
    both = partial(base, x=x)  # noqa: F821 - the bare `partial` intrinsic is reserved
    return both()


@graph
def dotted_binding(x: int, y: int) -> int:
    """Bind a module-qualified task."""
    configured = partial(tasks.add, y=y)  # noqa: F821 - the bare `partial` intrinsic is reserved
    return configured(x=x)


@graph
def inner_chain(x: int, y: int) -> int:
    """Add twice, for nested graph bindings."""
    first = add(x=x, y=y)
    return add(x=first, y=y)


@graph
def nested_graph_binding(x: int, y: int, z: int) -> int:
    """Bind a nested graph, fixing one of its inputs."""
    configured = partial(inner_chain, y=y)  # noqa: F821 - the bare `partial` intrinsic is reserved
    inner = configured(x=x)
    return add(x=inner, y=z)


@graph
def branch_binding(x: int, y: int, z: int, flag: bool) -> int:
    """Use one binding in both branch arms."""
    configured = partial(add, y=y)  # noqa: F821 - the bare `partial` intrinsic is reserved
    if flag:
        out = configured(x=x)
    else:
        out = configured(x=z)
    return out


@graph
def loop_binding(x: int, y: int) -> int:
    """Use one binding on every loop pass."""
    configured = partial(add, y=y)  # noqa: F821 - the bare `partial` intrinsic is reserved
    total = x
    while is_positive(value=total):
        total = configured(x=total)
    return total


@graph
def fixed_snapshot(x: int, y: int, flag: bool) -> int:
    """Fixed values capture declaration-time references, not later rebindings."""
    configured = partial(add, y=y)  # noqa: F821 - the bare `partial` intrinsic is reserved
    if flag:
        y = add(x=x, y=1)
    else:
        y = add(x=x, y=2)
    return configured(x=y)


@graph
def namespace_merge(config: Configuration) -> int:
    """Fix one namespace field and pass the rest at the call."""
    configured = partial(read_nested_count, config={'settings': {'count': 3, 'nullable': None}})  # noqa: F821
    return configured(config={'label': 'merged'})


@graph
def ordered_use(x: int, y: int) -> int:
    """Order a binding use after an earlier call."""
    configured = partial(add, y=y)  # noqa: F821 - the bare `partial` intrinsic is reserved
    first = prepare(value=x)
    return configured(x=x, after=first)


# rejected at lowering: a binding takes one name, not two.
@graph
def unpack_binding(x: int, y: int) -> int:
    """Unpack a binding; bindings are not placements."""
    first, second = partial(add, y=y)  # noqa: F821 - the bare `partial` intrinsic is reserved
    return {'first': first, 'second': second}


# rejected at lowering: binding names bind once.
@graph
def duplicate_binding(x: int, y: int) -> int:
    """Bind one name twice; each binding needs its own name."""
    configured = partial(add, y=y)  # noqa: F821 - the bare `partial` intrinsic is reserved
    configured = partial(add, x=x)  # noqa: F821 - the bare `partial` intrinsic is reserved
    return configured(x=x)


# rejected at lowering: fixed values are wires or literals.
@graph
def inline_fixed(x: int, y: int) -> int:
    """Fix a computed value; compute it in a task or pass it at the call."""
    configured = partial(add, y=x + 1)  # noqa: F821 - the bare `partial` intrinsic is reserved
    return configured(x=x)


# rejected at lowering: fixed values cannot call.
@graph
def call_fixed(x: int, y: int) -> int:
    """Fix a call; calls run at their own placement."""
    configured = partial(add, y=add(x=x, y=1))  # noqa: F821 - the bare `partial` intrinsic is reserved
    return configured(x=x)


# rejected at lowering: a binding fixes named inputs, not positions.
@graph
def positional_fixed_target(x: int, y: int) -> int:
    """Fix a target positionally; name it instead."""
    configured = partial(add, y)  # noqa: F821 - the bare `partial` intrinsic is reserved
    return configured(x=x)


# rejected at lowering: bindings take no unpacking.
@graph
def spread_fixed(bundle: AddBundle, z: int) -> int:
    """Spread into a binding; wire its ports one by one."""
    configured = partial(add, **bundle)  # noqa: F821 - the bare `partial` intrinsic is reserved
    return configured(x=z)


# rejected at lowering: ordering is per use, not per binding.
@graph
def after_fixed(x: int, y: int) -> int:
    """Fix an ordering edge; pass it at the call instead."""
    first = prepare(value=x)
    configured = partial(add, after=first)  # noqa: F821 - the bare `partial` intrinsic is reserved
    return configured(x=x, y=y)


# rejected at lowering: fixed inputs follow the target contract.
@graph
def unknown_fixed_input(x: int, y: int) -> int:
    """Fix an undeclared input; check the spelling."""
    configured = partial(add, z=y)  # noqa: F821 - the bare `partial` intrinsic is reserved
    return configured(x=x)


# rejected at lowering: fixed and use-site values merge, never repeat.
@graph
def duplicate_use_input(x: int, y: int) -> int:
    """Pass a fixed input again; pass it once."""
    configured = partial(add, y=y)  # noqa: F821 - the bare `partial` intrinsic is reserved
    return configured(x=x, y=y)


# rejected at lowering: namespace leaves merge field by field.
@graph
def duplicate_nested_leaf(config: Configuration) -> int:
    """Repeat a fixed namespace leaf at the call; pass it once."""
    configured = partial(read_nested_count, config={'settings': {'count': 3, 'nullable': None}})  # noqa: F821
    return configured(config={'settings': {'count': 4, 'nullable': None}})


# rejected at lowering: uses wire every required input.
@graph
def missing_use_input(x: int) -> int:
    """Leave a required input unwired at the only use."""
    configured = partial(add)  # noqa: F821 - the bare `partial` intrinsic is reserved
    return configured(x=x)


# rejected at lowering: bindings resolve to registered declarations.
@graph
def unknown_target(x: int, y: int) -> int:
    """Bind an undefined name; check the spelling."""
    configured = partial(frobnicate, y=y)  # noqa: F821 - the unknown name is rejected
    return configured(x=x)


# rejected at lowering: only tasks and graphs bind.
@graph
def unregistered_target(x: int, y: int) -> int:
    """Bind an undecorated function; only registered tasks and graphs bind."""
    configured = partial(plain_add, y=y)  # noqa: F821 - the bare `partial` intrinsic is reserved
    return configured(x=x)


# rejected at lowering: a name cannot be both a wire and a declaration.
@graph
def wire_target(x: int, y: int) -> int:
    """Bind a wire; bind a task or graph instead."""
    first = add(x=x, y=y)
    configured = partial(first, y=y)  # noqa: F821 - the bare `partial` intrinsic is reserved
    return configured(x=x)


# rejected at lowering: bindings must be called with their remaining inputs.
@graph
def binding_as_value(x: int, y: int) -> int:
    """Pass a binding as an argument; call it instead."""
    configured = partial(add, y=y)  # noqa: F821 - the bare `partial` intrinsic is reserved
    return add(x=configured, y=1)


# rejected at lowering: a binding is not a placement.
@graph
def dangling_partial(x: int, y: int) -> int:
    """Return a binding without calling it."""
    return partial(add, y=y)  # noqa: F821 - the bare `partial` intrinsic is reserved


# rejected at lowering: `partial` names the intrinsic, not an input.
@graph
def input_named_partial(partial: int, y: int) -> int:
    """Take a graph input named `partial`; rename it instead."""
    return add(x=partial, y=y)


# rejected at lowering: `partial` names the intrinsic, not a placement.
@graph
def assign_named_partial(x: int, y: int) -> int:
    """Assign to `partial`; pick another name instead."""
    partial = add(x=x, y=y)
    return partial


# rejected at lowering: arms expose wires, not bindings.
@graph
def branch_local_binding(x: int, y: int, flag: bool) -> int:
    """Declare a binding inside an arm; declare it before the branch instead."""
    if flag:
        configured = partial(add, y=y)  # noqa: F821 - the bare `partial` intrinsic is reserved
    else:
        configured = partial(add, y=y)  # noqa: F821 - the bare `partial` intrinsic is reserved
    return configured(x=x)
