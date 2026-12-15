###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Calls declarations shared by the graph behavior suites."""

import typing as t
from functools import partial

from aiida.engine import Forward, graph
from tests.engine.processes.graphs.programs import tasks
from tests.engine.processes.graphs.programs.port_models import AddBundle, ConfigBundle, PartialBundle
from tests.engine.processes.graphs.programs.tasks import (
    add,
    collision_add,
    decrement,
    fail_always,
    generic_add,
    is_positive,
    maybe_add,
    multiply,
    read_nested_count,
)


def plain_add(x: int, y: int) -> int:
    """Add without a task decorator; graphs only call registered tasks."""
    return x + y


@graph
def argument_free_bind(x: int, y: int) -> int:
    configured = chain.bind()
    result = configured(x=x, y=y)
    return result


@graph
def chain(x: int, y: int) -> int:
    """Use two calls that return whole results."""
    first = add(x=x, y=y)
    result = add(x=first, y=y)
    return result


@graph
def reused_subgraph(x: int, enabled: bool) -> int:
    first = multiply_add(x=x, y=2, z=1)
    configured = partial(multiply_add, y=2)
    if enabled:
        result = configured(x=first, z=1)
    else:
        result = multiply_add(x=first, y=2, z=1)
    return result


@graph
def redefined_child(value: int) -> int:
    """Provide the original definition, as if declared in an earlier notebook cell."""
    result = add(x=value, y=1)
    return result


original_child = redefined_child


@graph
def redefined_child(value: int) -> int:
    """Provide a different definition with the same qualified name."""
    first = original_child(value=value)
    result = add(x=first, y=10)
    return result


@graph
def calls_redefined_child(value: int) -> int:
    """Call both definitions and reuse the first by its saved name."""
    first = original_child(value=value)
    second = redefined_child(value=first)
    result = original_child(value=second)
    return result


@graph
def multiply_add(x: int, y: int, z: int) -> int:
    """Return the arithmetic result for the local multiply-add workflow example."""
    product = multiply(x=x, y=y)
    result = add(x=product, y=z)
    return result


@graph
def diamond(x: int) -> int:
    """Fan two additions into one."""
    left = add(x=x, y=1)
    right = add(x=x, y=2)
    result = add(x=left, y=right)
    return result


@graph()
def labelled(x: int) -> int:
    """Use the fully qualified name with the parenthesized decorator."""
    result = add(x=x, y=1)
    return result


@graph
def failed(x: int) -> int:
    """Fail through a broken task call."""
    first = fail_always(x=x)
    result = add(x=first, y=1)
    return result


@graph
def collision(x: int) -> int:
    """Place three tasks across two callees."""
    first = add(x=x, y=1)
    second = add(x=first, y=1)
    result = collision_add(x=second, y=1)
    return result


@graph
def positional_task_arguments(value: int) -> int:
    """Call with positional arguments, bound through signature order."""
    result = add(value, 1)
    return result


@graph
def nested(x: int, y: int) -> int:
    """Nest one graph in another."""
    inner = chain(x=x, y=y)
    result = add(x=inner, y=x)
    return result


@graph
def named_calls(x: int) -> int:
    """Name a module-qualified task call and a subgraph call."""
    prepare = tasks.add.bind('prepare_sum')
    finish = chain.bind(catch=False).bind('unused').bind('finish_sum')
    first = prepare(x, 2)
    result = finish(x=first, y=1)
    return result


@graph
def named_nested_call(x: int) -> int:
    """Reserve the explicit name before the inner call generates its name."""
    result = add.bind(alias='add')(x=add(x=x, y=1), y=2)
    return result


@graph
def duplicate_call_alias(x: int) -> int:
    first = add.bind(alias='same')(x=x, y=1)
    result = add.bind(alias='same')(x=first, y=2)
    return result


@graph
def alias_after_generated_name(x: int) -> int:
    first = add(x=x, y=1)
    result = add.bind(alias='add')(x=first, y=2)
    return result


@graph
def invalid_call_alias(x: int) -> int:
    result = add.bind(alias='not-a-label')(x=x, y=1)
    return result


@graph
def dynamic_call_alias(x: int, name: str) -> int:
    result = add.bind(alias=name)(x=x, y=1)
    return result


@graph
def reconfigured_callers(x: int) -> int:
    original = add.bind('first')
    second = original.bind('second')(x=x, y=2)
    result = original(x=second, y=1)
    return result


@graph
def caller_in_branches(x: int) -> int:
    condition = add.bind('adjust')
    positive = is_positive(value=x)
    if positive:
        result = condition(x=x, y=1)
    else:
        result = condition(x=x, y=-1)
    return result


@graph
def caller_as_output(x: int) -> int:
    configured = add.bind(alias='named')
    return configured


@graph
def fstring_call_alias(x: int) -> int:
    result = add.bind(f'sum_{x}')(x=x, y=1)
    return result


@graph
def unknown_call_option(x: int) -> int:
    result = add.bind(name='named')(x=x, y=1)
    return result


@graph
def unpacked_call_options(x: int) -> int:
    result = add.bind(**{'alias': 'named'})(x=x, y=1)
    return result


@graph
def starred_call_options(x: int) -> int:
    result = add.bind(*('named',))(x=x, y=1)
    return result


@graph
def override_graph_catch(x: int, y: int) -> int:
    configured = chain.bind(catch=True)
    result = configured.bind(catch=False)(x=x, y=y)
    return result


@graph
def invalid_graph_catch(x: int, y: int) -> int:
    result = chain.bind(catch=True)(x=x, y=y)
    return result


@graph
def duplicate_call_option(x: int) -> int:
    result = add.bind('first', alias='second')(x=x, y=1)
    return result


@graph
def reused_partial(x: int) -> int:
    configured = partial(tasks.add, y=1 + x)
    first = configured(x)
    result = configured(first)
    return result


@graph
def partial_subgraph(x: int, z: int) -> int:
    configured = partial(partial(multiply_add.bind('calibrated'), x=x), z=z)
    result = configured(3)
    return result


@graph
def partial_namespace(count: int) -> int:
    result = partial(read_nested_count, config={'settings': {'count': count}})(config={'settings': {'nullable': None}})
    return result


@graph
def partial_in_loop(start: int, total: int) -> int:
    remaining = add(x=start, y=0)
    add_initial = partial(add, x=1 + remaining)
    while is_positive(value=remaining):
        remaining = decrement(value=remaining)
        if remaining >= 0:
            total = add_initial(total)
    return total


@graph
def partial_shares_region_input(value: int, enabled: bool) -> int:
    configured = partial(add, x=value)
    if enabled:
        result = configured(y=value)
    else:
        result = add(x=value, y=value)
    return result


@graph
def partial_keeps_initial_loop_value(start: int, total: int) -> int:
    remaining = add(x=start, y=0)
    add_initial = partial(add, x=remaining)
    while is_positive(value=remaining):
        remaining = decrement(value=remaining)
        total = add_initial(total)
    return total


@graph
def partial_duplicate_at_invocation(x: int) -> int:
    result = partial(add, x=1)(x=x, y=2)
    return result


@graph
def partial_duplicate_at_configuration(x: int) -> int:
    result = partial(partial(add, x=1), x=x)(y=2)
    return result


@graph
def partial_unknown_input(x: int) -> int:
    result = partial(add, z=1)(x=x, y=2)
    return result


@graph
def partial_computed_input(x: int) -> int:
    result = partial(add, y=add(x=x, y=1))(x)
    return result


@graph
def partial_positional_input(x: int) -> int:
    result = partial(add, 2)(x)
    return result


@graph
def nested_multiply_add(x: int, y: int, z: int) -> int:
    """Nest the multiply-add graph once."""
    intermediate = multiply_add(x=x, y=y, z=z)
    result = add(x=intermediate, y=1)
    return result


@graph
def optional_result(x: int, flag: bool) -> int | None:
    """Return an optional task output."""
    result = maybe_add(x=x, flag=flag)
    return result


@graph
def spread_bundle(bundle: AddBundle) -> int:
    """Spread a namespace across task ports."""
    result = add(**bundle)
    return result


@graph
def forward_add_bundle(bundle: AddBundle) -> AddBundle:
    return bundle


@graph
def spread_call(bundle: AddBundle) -> int:
    """A spread must read an existing namespace, not schedule a new call."""
    result = add(**forward_add_bundle(bundle=bundle))
    return result


@graph
def spread_nested(bundle: ConfigBundle) -> int:
    """Spread a namespace-typed port whole."""
    result = read_nested_count(**bundle)
    return result


@graph
def forwarded_add(bundle: t.Annotated[t.Any, Forward(add)]) -> int:
    """Mirror a task's inputs as one group input."""
    result = add(**bundle)
    return result


@graph
def forwarded_nested(bundle: t.Annotated[t.Any, Forward(nested_multiply_add)]) -> int:
    """Mirror a nested graph's inputs as one group input."""
    result = nested_multiply_add(**bundle)
    return result


@graph
def forwarded_exclude(bundle: t.Annotated[t.Any, Forward(add, exclude=('y',))]) -> int:
    """Mirror a task's inputs minus excluded ports."""
    result = add(**bundle, y=2)
    return result


# rejected at lowering: dynamic mappings have no static fields to spread.
@graph
def expanded_task_arguments(values: dict[str, int]) -> int:
    """Call with unpacked arguments; dynamic mappings have no static fields to spread."""
    result = add(**values)
    return result


# rejected at lowering: calls cannot recurse.
@graph
def recursive_call(value: int) -> int:
    """Call itself; the spec would be infinite."""
    result = recursive_call(value=value)
    return result


@graph
def unused_recursive_bind(value: int) -> int:
    _unused = unused_recursive_bind.bind('unused')
    return value


@graph
def recursive_partial(value: int) -> int:
    configured = partial(recursive_partial, value=value)
    result = configured()
    return result


# rejected at lowering: built-ins cannot run here.
@graph
def builtin_call(values: list[int]) -> int:
    """Call a built-in; built-ins cannot run here."""
    count = len(values)
    result = add(x=count, y=1)
    return result


# rejected at lowering: calls resolve to declared names.
@graph
def unknown_call(value: int) -> int:
    """Call an undefined name; check the spelling."""
    result = frobnicate(value)  # noqa: F821
    return result


# rejected at lowering: only registered tasks and graphs lower.
@graph
def unregistered_call(value: int) -> int:
    """Call an undecorated function; only registered tasks and graphs lower."""
    result = plain_add(x=value, y=1)
    return result


# rejected at lowering: sequences cannot spread; each input wires by name.
@graph
def starred_call(value: int) -> int:
    """Spread a sequence into a call; each input wires by name."""
    result = add(*[value, 1])
    return result


# rejected at lowering: calls wire every required input.
@graph
def missing_task_input(x: int) -> int:
    """Omit a required task input."""
    result = add(x=x)
    return result


# rejected at lowering: spread bundles carry every required port.
@graph
def spread_missing(bundle: PartialBundle) -> int:
    """Spread without a required port; the missing check reports it."""
    result = add(**bundle)
    return result


# rejected at lowering: only namespaces spread.
@graph
def spread_leaf(value: int) -> int:
    """Spread a single value; only namespaces spread."""
    result = add(**value)
    return result


# rejected at lowering: each port is given once.
@graph
def spread_override(bundle: AddBundle) -> int:
    """Spread a port given explicitly too; each port is given once."""
    result = add(**bundle, x=1)
    return result


# rejected at lowering: each port is given once.
@graph
def spread_double(bundle: AddBundle) -> int:
    """Spread one port twice; each port is given once."""
    result = add(**bundle, **bundle)
    return result


# rejected at lowering: every spread field matches a port.
@graph
def spread_extra(bundle: ConfigBundle) -> int:
    """Spread a field no port wants; every field must match."""
    result = add(**bundle)
    return result


# rejected at lowering: only tasks and graphs forward.
@graph
def forwarded_unknown(bundle: t.Annotated[t.Any, Forward(int)]) -> int:
    """Forward a non-task; only tasks and graphs forward."""
    result = add(**bundle)
    return result


# rejected at lowering: exclusions name declared input paths.
@graph
def forwarded_exclude_unknown(bundle: t.Annotated[t.Any, Forward(add, exclude=('z',))]) -> int:
    """Exclude an unknown input; exclusions name declared paths."""
    result = add(**bundle)
    return result


@graph
def namespaced_call(x: int, y: int) -> int:
    """Call tasks through a module namespace."""
    result = tasks.add(x=x, y=y)
    return result


# rejected at lowering: calls must name an importable declaration.
@graph
def namespaced_unknown(x: int) -> int:
    """Call through an unimported module; check the spelling."""
    result = nosuchmod.add(x=x, y=1)  # noqa: F821
    return result


# rejected at lowering: a name cannot be both a wire and a declaration.
@graph
def namespaced_shadowed(x: int) -> int:
    """Call through a name that is also a wire."""
    tasks = add(x=x, y=1)
    result = tasks.add(x=tasks, y=1)
    return result


@graph
def generic_chain(x: int, y: int) -> int:
    """Chain a solved generic output into a typed port."""
    total = generic_add(a=x, b=y)
    result = decrement(value=total)
    return result


@graph
def generic_mixed(x: int, y: float) -> int | float:
    """A mixed generic call stays broad."""
    result = generic_add(a=x, b=y)
    return result


# rejected at lowering: wirings outside the constraint union fail.
@graph
def generic_str_input(value: str) -> int:
    """Wire outside the constraint union; constraints still check."""
    result = generic_add(a=value, b=1)
    return result


@graph
def daemon_proving(x: int, flag: bool) -> int:
    """Combine solved generics with a loop in a missing-else arm."""
    total = generic_add(a=x, b=1)
    if flag:
        while is_positive(value=total):
            total = decrement(value=total)
    return total


AddInputs = t.Annotated[t.Any, Forward(add)]


@graph
def forwarded_alias(bundle: AddInputs) -> int:
    """Mirror a task's inputs through a module-level alias."""
    result = add(**bundle)
    return result


@graph
def nested_then_independent(x: int, y: int) -> int:
    """Expose an independent successor for explicit ordering tests."""
    _ = chain(x=x, y=y)
    result = add(x=x, y=1)
    return result
