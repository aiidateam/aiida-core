###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Loops declarations shared by the graph behavior suites."""

from aiida.engine.processes.graphs.lowering import graph
from tests.engine.processes.graphs.programs import tasks as task_module
from tests.engine.processes.graphs.programs.port_models import Settings
from tests.engine.processes.graphs.programs.ports import nullable_return
from tests.engine.processes.graphs.programs.tasks import add, arithmetic_pair, decrement, is_positive


@graph
def namespaced_loop(value: int) -> int:
    """Call through a module namespace inside a loop body."""
    total = task_module.add(x=value, y=1)
    while task_module.is_positive(value=total):
        total = task_module.decrement(value=total)
    return total


@graph
def countdown(value: int, condition: bool) -> int:
    """Loop until a task-computed condition clears."""
    while condition:
        value = decrement(value=value)
        condition = is_positive(value=value)
    return value


@graph
def countdown_then_add(value: int, condition: bool) -> int:
    """Consume a loop output downstream, including when the loop never runs."""
    while condition:
        value = decrement(value=value)
        condition = is_positive(value=value)
    return add(x=value, y=1)


@graph
def countdown_call(value: int) -> int:
    """Loop on an inline predicate call, re-evaluated every iteration."""
    while is_positive(value=value):
        value = decrement(value=value)
    return value


@graph
def nested_branch_in_loop(value: int) -> int:
    """Branch inside a loop; arms rebind loop state like assignments do."""
    total = add(x=value, y=1)
    while is_positive(value=total):
        if is_positive(value=total):
            total = decrement(value=total)
        total = decrement(value=total)
    return total


@graph
def nested_condition_update(value: int, running: bool) -> int:
    """Rebind the loop check only inside nested branches; every path updates it."""
    while running:
        if is_positive(value=value):
            if is_positive(value=value):
                running = is_positive(value=value)
            else:
                running = is_positive(value=value)
        elif is_positive(value=value):
            running = is_positive(value=value)
        else:
            running = is_positive(value=value)
        value = decrement(value=value)
    return value


# rejected at lowering: loop state comes from enclosing names.
@graph
def fanout(values: list[int]) -> int:
    """Bind a fresh task result per pass; bind the name before the loop instead."""
    for value in values:
        result = add(x=value, y=1)
    return result


# rejected at lowering: write out one call per value instead.
@graph
def list_comprehension(values: list[int]) -> int:
    """Map over inputs inline; scatter is a runtime control, not syntax.

    Unroll the calls instead.
    """
    _ = [add(x=value, y=1) for value in values]
    return add(x=1, y=1)


# rejected at lowering: loop state comes from enclosing names.
@graph
def fresh_name_in_loop(value: int) -> int:
    """Bind a fresh name in a loop; state must be bound before the loop."""
    total = add(x=value, y=1)
    while is_positive(value=total):
        fresh = add(x=total, y=1)
        total = add(x=fresh, y=1)
    return total


# rejected at lowering: a branch or loop body only sees names defined around it.
@graph
def unknown_name_in_loop(value: int) -> int:
    """Read an unknown name in a loop body; only enclosing names are visible."""
    total = add(x=value, y=1)
    while is_positive(value=total):
        total = add(x=total, y=zz_missing_value)  # noqa: F821 - the undefined name is rejected
    return total


@graph
def nested_loops(value: int) -> int:
    """Loop inside a loop; inner state threads through the region."""
    total = add(x=value, y=1)
    rough = is_positive(value=total)
    step = decrement(value=total)
    while rough:
        while is_positive(value=step):
            step = decrement(value=step)
        total = decrement(value=step)
        step = decrement(value=total)
        rough = is_positive(value=total)
    return total


@graph
def never_entered_optional(rounds: int, value: int | None = None) -> dict[str, int | None]:
    """Carry an optional input through a loop; an unset one stays absent when the loop never runs."""
    count = add(x=rounds, y=0)
    while is_positive(value=count):
        value = nullable_return(value=count)
        count = decrement(value=count)
    return {'direct': value, 'wired': nullable_return(value=value)}


@graph
def loop_pair_sum(value: int, rounds: int) -> int:
    """Rebind a namespace across loop iterations; each pass adds one."""
    pair = arithmetic_pair(x=value, y=0)
    count = add(x=rounds, y=0)
    while is_positive(value=count):
        pair = arithmetic_pair(x=pair.sum, y=1)
        count = decrement(value=count)
    return pair.sum


@graph
def loop_nullable_namespace(first: Settings, second: Settings, rounds: int) -> int:
    """Carry a namespace with a `None` leaf across loop iterations."""
    count = add(x=rounds, y=0)
    while is_positive(value=count):
        if is_positive(value=count):
            first = second
        count = decrement(value=count)
    return first.count


@graph
def countdown_augassign(value: int, condition: bool) -> int:
    """Step a loop counter with `-=` instead of rebinding through a task."""
    while condition:
        value -= 1
        condition = is_positive(value=value)
    return value


@graph
def bump_augassign(value: int, flag: bool) -> int:
    """Rebind branch arms with `+=` and `*=` instead of plain assignment."""
    total = add(x=value, y=1)
    if flag:
        total += 10
    else:
        total *= 2
    return total


# rejected at lowering: a name cannot be reassigned at the graph level.
@graph
def augassign_top(value: int) -> int:
    """Rebind at the graph level; each straight-line name binds once."""
    total = add(x=value, y=1)
    total += 1
    return total


# rejected at lowering: powers `**` are not supported inline.
@graph
def augassign_power(value: int) -> int:
    """Square a loop counter in place; powers belong in a task."""
    total = add(x=value, y=1)
    while is_positive(value=total):
        total **= 2
        total = decrement(value=total)
    return total


# rejected at lowering: augmented assignment rebinds a whole wire instead of mutating it.
@graph
def augassign_member(value: int) -> int:
    """Bump a namespace field in place; rebind a plain name instead."""
    pair = arithmetic_pair(x=value, y=0)
    pair.sum += 1
    return pair.sum


# rejected at lowering: names only exist after a call or an input introduces them.
@graph
def augassign_unknown(value: int) -> int:
    """Update a name with no earlier binding; assign it first instead."""
    missing += 1  # noqa: F841, F821 - unbound augmented target is rejected
    return add(x=value, y=1)


@graph
def inline_temp_in_loop(value: int, condition: bool) -> int:
    """Bind a fresh inline temporary per iteration; it checkpoints on the iteration child."""
    while condition:
        step = value - 1
        value = decrement(value=step)
        condition = is_positive(value=value)
    return value


# rejected at lowering: loop state comes from enclosing names.
@graph
def alias_in_loop(value: int, condition: bool) -> int:
    """Alias a wire fresh in the loop; bind the name before the loop instead."""
    total = add(x=value, y=1)
    while condition:
        step = total
        total = add(x=step, y=1)
        condition = is_positive(value=total)
    return total


@graph
def sum_values(values: list[int]) -> int:
    """Add every item of a typed list; restarts resume from the stored position."""
    total = add(x=0, y=0)
    for item in values:
        total = add(x=total, y=item)
    return total


@graph
def sum_doubled(values: list[int]) -> int:
    """Iterate an earlier inline map; the member contract travels on the map."""
    doubled = [item * 2 for item in values]
    total = add(x=0, y=0)
    for item in doubled:
        total = add(x=total, y=item)
    return total


# rejected at lowering: for loops take no else.
@graph
def for_else(values: list[int]) -> int:
    """Run an else after the items; for loops take no else."""
    total = add(x=0, y=0)
    for item in values:
        total = add(x=total, y=item)
    else:  # noqa: PLW0120 - `for`/`else` without `break` is rejected
        total = add(x=total, y=1)
    return total


# rejected at lowering: for loops bind one item name.
@graph
def for_unpack(values: list[int]) -> int:
    """Unpack each element in the target; name one item instead."""
    total = add(x=0, y=0)
    for first, second in values:
        total = add(x=total, y=first)
    return total


# rejected at lowering: for loops iterate a `list` wire by name or `range(...)`.
@graph
def for_call(values: list[int]) -> int:
    """Iterate a call result directly; pass the collection by name instead."""
    total = add(x=0, y=0)
    for item in sorted(values):
        total = add(x=total, y=item)
    return total


# rejected at lowering: the iterated collection stays fixed while the loop runs.
@graph
def for_rebind(values: list[int]) -> int:
    """Rebind the iterated collection; rebind a copy instead."""
    total = add(x=0, y=0)
    for item in values:
        values = values  # noqa: PLW0127 - rebinding the iterated collection is rejected
        total = add(x=total, y=item)
    return total


@graph
def repeat_three() -> int:
    """Count three `range(3)` passes."""
    total = add(x=0, y=0)
    for i in range(3):
        total = add(x=total, y=1)
    return total


@graph
def sum_range() -> int:
    """Add `range(2, 6)` positions."""
    total = add(x=0, y=0)
    for i in range(2, 6):
        total = add(x=total, y=i)
    return total


@graph
def sum_stepped() -> int:
    """Add `range(6, 0, -2)` positions."""
    total = add(x=0, y=0)
    for i in range(6, 0, -2):
        total = add(x=total, y=i)
    return total


@graph
def sum_negative() -> int:
    """Add `range(-3, 0)` positions."""
    total = add(x=0, y=0)
    for i in range(-3, 0):
        total = add(x=total, y=i)
    return total


@graph
def sum_empty_range() -> int:
    """Skip `range(0)` without entering the body."""
    total = add(x=7, y=0)
    for i in range(0):
        total = add(x=total, y=i)
    return total


@graph
def sum_runtime_step(n: int, step: int) -> int:
    """Count `range(0, n, step)` passes with runtime bounds."""
    total = add(x=0, y=0)
    for i in range(0, n, step):
        total = add(x=total, y=1)
    return total


# rejected at lowering: range() takes one to three positional integer bounds.
@graph
def range_arity() -> int:
    """Call `range()` with no bounds; pass the bounds by position instead."""
    total = add(x=0, y=0)
    for i in range():
        total = add(x=total, y=1)
    return total


# rejected at lowering: range() step must not be zero.
@graph
def range_zero_step() -> int:
    """Step `range(0, 5, 0)`; pass a nonzero step instead."""
    total = add(x=0, y=0)
    for i in range(0, 5, 0):
        total = add(x=total, y=1)
    return total


# rejected at lowering: range() stop must be an integer.
@graph
def range_float() -> int:
    """Stop `range(2.5)`; pass integer literals or `int` wires instead."""
    total = add(x=0, y=0)
    for i in range(2.5):
        total = add(x=total, y=i)
    return total


# rejected at lowering: the range position needs a name of its own.
@graph
def range_shadow() -> int:
    """Reuse a bound name as the range position; bind the position to a new name instead."""
    i = add(x=0, y=0)
    for i in range(3):
        i = add(x=i, y=1)  # noqa: PLW2901 - rebinding the range position is rejected
    return i


# rejected at lowering: the range position advances itself each pass.
@graph
def range_rebind() -> int:
    """Rebind the range position in the body; bind progress to a new name instead."""
    total = add(x=0, y=0)
    for i in range(3):
        i = add(x=total, y=1)  # noqa: PLW2901 - rebinding the range position is rejected
        total = add(x=total, y=i)
    return total


@graph
def break_on_flag(value: int, flag: bool) -> int:
    """Exit the loop from a nested branch; the flag checkpoints as loop state."""
    total = add(x=value, y=1)
    while is_positive(value=total):
        if flag:
            break
        total = decrement(value=total)
    return total


@graph
def continue_past_even(value: int) -> int:
    """Skip even positions; the continue flag resets every pass."""
    total = add(x=0, y=0)
    for i in range(0, value):
        if i % 2 == 0:
            continue
        total = add(x=total, y=i)
    return total


@graph
def nested_break_inner(value: int, rounds: int) -> int:
    """A break targets the nearest loop; the outer loop keeps running."""
    total = add(x=0, y=0)
    count = add(x=rounds, y=0)
    while is_positive(value=count):
        for i in range(0, value):
            if i > 1:
                break
            total = add(x=total, y=1)
        count = decrement(value=count)
    return total


@graph
def break_never_entered(value: int, running: bool) -> int:
    """A loop that never runs ignores the jumps in its body."""
    total = add(x=value, y=0)
    while running:
        if is_positive(value=total):
            break
        total = decrement(value=total)
    return total


@graph
def break_countdown(value: int, flag: bool) -> int:
    """Break out of a plain-name loop; the wrapped test re-checks the flag first."""
    total = add(x=value, y=1)
    running = is_positive(value=total)
    while running:
        if flag:
            break
        total = decrement(value=total)
        running = is_positive(value=total)
    return total


@graph
def sum_until(values: list[int], limit: int) -> int:
    """Add items until the running total passes the limit."""
    total = add(x=0, y=0)
    for item in values:
        total += item
        if total > limit:
            break
    return total


@graph
def break_after_passes(value: int) -> int:
    """Break once the running total turns positive; earlier passes checkpoint normally."""
    total = add(x=0, y=0)
    count = add(x=value, y=0)
    while is_positive(value=count):
        count = decrement(value=count)
        total = add(x=total, y=1)
        if is_positive(value=total - 1):
            break
    return total


# rejected at lowering: only the taken arm of an `if` can break or continue.
@graph
def break_else_arm(value: int, flag: bool) -> int:
    """Break from the `else` arm; test the exit first instead."""
    total = add(x=value, y=1)
    while is_positive(value=total):
        if flag:
            total = decrement(value=total)
        else:
            break
        total = decrement(value=total)
    return total


# rejected at lowering: while loops need a named check and no else.
@graph
def while_else(value: int, condition: bool) -> int:
    """Run an `else` after the loop; loops take no else."""
    total = add(x=value, y=0)
    while condition:
        total = decrement(value=total)
        condition = is_positive(value=total)
    else:  # noqa: PLW0120 - `while`/`else` without `break` is rejected
        total = add(x=total, y=1)
    return total


@graph
def loop_return_direct(value: int) -> int:
    """Return the decremented total straight from the loop body."""
    total = value
    while is_positive(value=total):
        total = decrement(value=total)
        return total
    return total


@graph
def loop_return_both(value: int, flag: bool) -> int:
    """Return from either arm of a body-level branch."""
    total = add(x=value, y=1)
    while is_positive(value=total):
        if flag:
            return total
        else:
            return decrement(value=total)
    return total


@graph
def loop_return_for(values: list[int], fallback: int) -> int:
    """Return the first element straight from a `for` body."""
    for item in values:
        return item
    return fallback


# rejected at lowering: a `return` from a loop needs the loop to lead directly to one final `return`.
@graph
def loop_return_trailing(value: int) -> int:
    """Return from a loop with work still to do; lead straight to the final `return` instead."""
    total = value
    while is_positive(value=total):
        return total
    total = add(x=total, y=1)
    return total


# rejected at lowering: a `return` from a loop falls back to one wire.
@graph
def loop_return_call_fallback(value: int) -> int:
    """Return from a loop onto a call; bind the fallback to a name instead."""
    total = value
    while is_positive(value=total):
        return total
    return add(x=total, y=1)


# rejected at lowering: a `return` in a loop must sit directly in the body or in one `if` arm.
@graph
def loop_return_nested(value: int, flag: bool) -> int:
    """Return from a nested arm; flatten the test to the loop body instead."""
    total = value
    while is_positive(value=total):
        if flag:
            if is_positive(value=total):
                return total
        total = decrement(value=total)
    return total


# rejected at lowering: only the taken arm of an `if` can return from a loop.
@graph
def loop_return_else_only(value: int, flag: bool) -> int:
    """Return from the `else` arm; test the exit first instead."""
    total = value
    while is_positive(value=total):
        if flag:
            total = decrement(value=total)
        else:
            return total
    return total


# rejected at lowering: a `return` from a loop needs the loop to lead directly to one final `return`.
@graph
def loop_return_nested_loop(value: int) -> int:
    """Return across a nested loop boundary; return from the innermost loop instead."""
    total = value
    while is_positive(value=total):
        while is_positive(value=total):
            return total
        total = decrement(value=total)
    return total


# rejected at lowering: a loop `return` names one value per exit.
@graph
def loop_return_mapping(value: int) -> int:
    """Return a mapping from a loop; bind the fields first instead."""
    total = value
    while is_positive(value=total):
        return {'total': total}
    return total
