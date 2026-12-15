###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Branches declarations shared by the graph behavior suites."""

from aiida.engine import graph
from tests.engine.processes.graphs.programs import ports as ports_module
from tests.engine.processes.graphs.programs import tasks as task_module
from tests.engine.processes.graphs.programs.port_models import Configuration, PartialBundle
from tests.engine.processes.graphs.programs.tasks import (
    ArithmeticPair,
    add,
    arithmetic_pair,
    branch_2,
    combine_model,
    decrement,
    half,
    is_positive,
    mismatched_alpha,
    mismatched_beta,
    read_answer,
    read_sum,
)


@graph
def external_choice(value: int, condition: bool) -> int:
    """Branch on an input flag."""
    if condition:
        selected_branch = add(x=value, y=1)
    else:
        selected_branch = add(x=value, y=2)
    return selected_branch


@graph
def elif_choice(value: int, first: bool, second: bool) -> int:
    """Keep the nested else/if structure of an elif distinct from a final else."""
    if first:
        result = add(x=value, y=1)
    elif second:
        result = add(x=value, y=2)
    else:
        result = add(x=value, y=3)
    return result


@graph
def sequential_branches(value: int, first: bool, second: bool) -> int:
    """Number branches independently of the surrounding task calls."""
    result = add(x=value, y=1)
    if first:
        result = add(x=result, y=1)
    if second:
        result = add(x=result, y=2)
    return result


@graph
def nested_choice(value: int, outer: bool, inner: bool) -> int:
    """A genuinely nested branch retains its own nested arm address."""
    if outer:
        if inner:
            result = add(x=value, y=1)
        else:
            result = add(x=value, y=2)
    else:
        result = add(x=value, y=3)
    return result


@graph
def namespaced_shadowed(value: int, condition: bool) -> int:
    """Call through a module name shadowed by a wire."""
    task_module = add(x=value, y=1)
    if condition:
        selected_branch = task_module.add(x=value, y=2)
    else:
        selected_branch = add(x=value, y=3)
    return selected_branch


@graph
def namespaced_choice(value: int, condition: bool) -> int:
    """Branch on an input flag, calling through a module namespace."""
    if condition:
        selected_branch = task_module.add(x=value, y=1)
    else:
        selected_branch = task_module.add(x=value, y=2)
    return selected_branch


@graph
def computed_choice(value: int) -> int:
    """Branch on a task-computed condition."""
    condition = is_positive(value=value)
    if condition:
        selected_branch = add(x=value, y=1)
    else:
        selected_branch = add(x=value, y=2)
    return selected_branch


@graph
def direct_condition(value: int) -> int:
    """Branch on a direct predicate call, bound like the explicit form."""
    if is_positive(value=value):
        selected_branch = add(x=value, y=1)
    else:
        selected_branch = add(x=value, y=2)
    return selected_branch


@graph
def reserved_branch_name(value: int, flag: bool) -> int:
    """Call a task named like generated branch step names."""
    first = branch_2(value=value)
    if flag:
        chosen = add(x=first, y=1)
    else:
        chosen = add(x=first, y=2)
    return chosen


@graph
def overwrite_if(value: int, flag: bool) -> int:
    """Overwrite a prior binding without reading it; keep it otherwise."""
    total = add(x=value, y=1)
    if flag:
        total = add(x=value, y=10)
    return total


@graph
def loop_in_branch(value: int, flag: bool) -> int:
    """Run a loop in each arm; both arms rebind loop state."""
    total = add(x=value, y=1)
    if flag:
        while is_positive(value=total):
            total = decrement(value=total)
    else:
        while is_positive(value=total):
            total = add(x=total, y=-2)
    return total


@graph
def loop_in_missing_else(value: int, flag: bool) -> int:
    """Run a loop in the only arm; skip keeps the prior binding."""
    total = add(x=value, y=1)
    if flag:
        while is_positive(value=total):
            total = decrement(value=total)
    return total


@graph
def overwrite_both(value: int, flag: bool) -> int:
    """Overwrite one name on both arms; the taken side wins."""
    total = add(x=value, y=1)
    if flag:
        total = add(x=total, y=10)
    else:
        total = add(x=total, y=100)
    return total


@graph
def alias_both(value: int, flag: bool) -> int:
    """Select between two existing values; no task runs in the arms."""
    first = add(x=value, y=1)
    second = add(x=value, y=2)
    if flag:
        chosen = first
    else:
        chosen = second
    return chosen


@graph
def alias_call(condition: int, flag: bool) -> int:
    """Select between a task output and an existing value."""
    first = add(x=condition, y=1)
    if flag:
        chosen = add(x=condition, y=10)
    else:
        chosen = first
    return chosen


@graph
def alias_input(value: int, other: int, flag: bool) -> int:
    """Select between a task output and a graph input of the same type."""
    if flag:
        chosen = add(x=value, y=1)
    else:
        chosen = other
    return chosen


@graph
def alias_inputs(value: int, other: int, flag: bool) -> int:
    """Alias two inputs of one type; same-type aliases merge."""
    if flag:
        chosen = value
    else:
        chosen = other
    return chosen


@graph
def field_select_arm(value: int, flag: bool) -> int:
    """Bind one field of a namespaced result directly in each arm."""
    pair = arithmetic_pair(x=value, y=3)
    if flag:
        selected = pair.sum
    else:
        selected = pair['product']
    return selected


# rejected at lowering: each assignment binds one name.
@graph
def chained_field_select_arm(value: int, flag: bool) -> int:
    """Merge a field assigned to two names with a task output."""
    pair = arithmetic_pair(x=value, y=3)
    if flag:
        selected = _alias = pair.sum
    else:
        selected = add(x=value, y=1)
    return selected


@graph
def forward_pair(value: int) -> int:
    """Wire a whole task outputs namespace into a whole task input namespace."""
    produced = arithmetic_pair(x=value, y=3)
    result = combine_model(pair=produced)
    return result


# rejected at lowering: a whole namespace feeds only a namespace port.
@graph
def forward_mismatch(value: int) -> int:
    """Wire a whole namespace into a leaf port; a namespace must land in a namespace."""
    produced = arithmetic_pair(x=value, y=3)
    result = add(x=produced, y=1)
    return result


# rejected at lowering: a static namespace must declare every forwarded field.
@graph
def forward_extra_field(value: int) -> int:
    """Wire a pair into a namespace declaring only `sum`; `product` has no port to land in."""
    produced = arithmetic_pair(x=value, y=3)
    result = read_sum(pair=produced)
    return result


@graph
def mismatched_type_branches(value: int, flag: bool) -> float:
    """Only one alternative of the joined type fits the return annotation."""
    if flag:
        chosen = add(x=value, y=1)
    else:
        chosen = half(x=value)
    return chosen


@graph
def distinct_producer_ports(value: int, condition: bool) -> int:
    """Bind outputs from differently named task ports to the same name."""
    if condition:
        selected_branch = mismatched_alpha(value=value)
    else:
        selected_branch = mismatched_beta(value=value)
    return selected_branch


# rejected at lowering: conditions are calls or names.
@graph
def boolean_condition(value: int, flag: bool) -> int:
    """Combine conditions with operators; conditions are calls or names."""
    if flag and value:
        chosen = add(x=value, y=1)
    else:
        chosen = add(x=value, y=2)
    return chosen


# rejected at lowering: conditions are calls or names.
@graph
def compare_condition(value: int) -> int:
    """Compare values directly in a branch condition."""
    if value > 0:
        chosen = add(x=value, y=1)
    else:
        chosen = add(x=value, y=2)
    return chosen


# rejected at lowering: branch explicitly instead.
@graph
def conditional_expression(value: int, flag: bool) -> int:
    """Try conditional task calls in a Python expression."""
    return add(x=value, y=1) if flag else add(x=value, y=2)


# rejected at lowering: bind before branching instead.
@graph
def walrus_condition(value: int, flag: bool) -> int:
    """Bind inside a condition; bind before branching instead."""
    if _ := flag:
        chosen = add(x=value, y=1)
    else:
        chosen = add(x=value, y=2)
    return chosen


# rejected at lowering: graphs declare one output at the end.
@graph
def early_return(value: int, flag: bool) -> int:
    """Return from a branch; graphs declare one output at the end."""
    if flag:
        result_2 = add(x=value, y=1)
        return result_2
    result = add(x=value, y=2)
    return result


# rejected at lowering: branch on conditions instead.
@graph
def match_statement(value: int) -> int:
    """Match structurally; branch on conditions instead."""
    match value:
        case 0:
            result = add(x=value, y=1)
            return result
        case _:
            result_2 = add(x=value, y=2)
            return result_2


# rejected at lowering: a missing else arm needs a prior binding.
@graph
def missing_else_unbound(value: int, flag: bool) -> int:
    """Overwrite without a prior binding; the kept value would not exist."""
    if flag:
        total = add(x=value, y=1)
    return total


# rejected at lowering: without an outer `else` the nested name may stay unbound.
@graph
def nested_missing_else_unbound(value: int, flag: bool, flip: bool) -> int:
    """Nest a branch without an outer `else`; the kept value would not exist."""
    if flag:
        if flip:
            selected = add(x=value, y=9)
        else:
            selected = add(x=value, y=1)
    return selected


@graph
def loop_arm_two_names(value: int, flag: bool) -> int:
    """Rebind two names in a loop arm; both leave the branch."""
    total = add(x=value, y=1)
    step = decrement(value=total)
    if flag:
        while is_positive(value=total):
            total = decrement(value=total)
            step = decrement(value=step)
    else:
        total = add(x=total, y=0)
    return total


@graph
def alias_mismatched(value: int, label: str, flag: bool) -> int:
    """Alias values of different types but declare an integer-only return."""
    if flag:
        chosen = value
    else:
        chosen = label
    return chosen


@graph
def alias_union(value: int, label: str, flag: bool) -> int | str:
    if flag:
        chosen = value
    else:
        chosen = label
    return chosen


@graph
def alias_namespace_both(value: int, flag: bool) -> ArithmeticPair:
    """Select between two whole task-output namespaces."""
    first = arithmetic_pair(x=value, y=3)
    second = arithmetic_pair(x=value, y=4)
    if flag:
        chosen = first
    else:
        chosen = second
    return chosen


@graph
def alias_namespace_mixed(value: int, flag: bool) -> ArithmeticPair:
    """Select between a whole namespace alias and a call producing the same declaration."""
    pair = arithmetic_pair(x=value, y=3)
    if flag:
        chosen = pair
    else:
        chosen = arithmetic_pair(x=value, y=4)
    return chosen


# rejected at lowering: branch outputs must agree on namespace declarations.
@graph
def alias_namespace_mismatched(value: int, flag: bool) -> int:
    """Alias a namespace on one arm and a leaf on the other; arms must agree."""
    pair = arithmetic_pair(x=value, y=3)
    single = add(x=value, y=1)
    if flag:
        chosen = pair
    else:
        chosen = single
    return chosen


# rejected at lowering: branch outputs must agree on namespace declarations.
@graph
def alias_namespace_call_mismatched(pair: PartialBundle, value: int, flag: bool) -> int:
    """Matching output keys do not make a namespace and scalar interchangeable."""
    if flag:
        x = pair
    else:
        x = add(x=value, y=1)
    return x


@graph
def call_namespace_both(value: int, flag: bool) -> int:
    """Call a namespace graph on both arms, then select one field."""
    if flag:
        chosen = ports_module.return_pair(x=value, y=3)
    else:
        chosen = ports_module.return_pair(x=value, y=4)
    return chosen.sum


@graph
def alias_namespace_single(first: PartialBundle, second: PartialBundle, flag: bool) -> int:
    """Select between two one-field namespaces; one field still forms a namespace."""
    if flag:
        chosen = first
    else:
        chosen = second
    return chosen.x


@graph
def field_select_namespace_arm(first: Configuration, second: Configuration, flag: bool) -> int:
    """Select one nested namespace field per arm, then read its leaf."""
    if flag:
        chosen = first.settings
    else:
        chosen = second.settings
    return chosen.count


@graph
def loop_arm_namespace(value: int, flag: bool) -> int:
    """Rebind a namespace in a loop arm; the missing `else` passes it through."""
    pair = arithmetic_pair(x=value, y=1)
    if flag:
        while is_positive(value=pair.product):
            pair = arithmetic_pair(x=pair.product, y=0)
    return pair.sum


@graph
def expression_arm(value: int, flag: bool) -> int:
    """Rebind a name to an expression result in a branch arm."""
    if flag:
        value = value + 1
    result = add(x=value, y=0)
    return result


@graph
def expression_arm_output(value: int, flag: bool) -> int:
    """Return a value that a branch arm may bind to an expression result."""
    if flag:
        value = value + 1
    return value


@graph
def captured_input_member(value: int, flag: bool) -> int:
    """Read a captured graph input natively as a collection member in a branch arm."""
    total = add(x=0, y=0)
    if flag:
        total = read_answer(values={'answer': value})
    return total


@graph
def expression_state_loop_arm(value: int, flag: bool) -> int:
    """Carry a native expression result into a loop nested inside a branch arm."""
    remaining = value - 1
    if flag:
        while is_positive(value=remaining):
            remaining = remaining - 1
    result = add(x=remaining, y=0)
    return result


@graph
def nested_plain(value: int, flag: bool, flip: bool) -> int:
    """Branch inside a branch arm; the inner dispatch stays in the body."""
    if flag:
        if flip:
            selected = add(x=value, y=9)
        else:
            selected = add(x=value, y=1)
    else:
        selected = add(x=value, y=2)
    return selected


@graph
def nested_alias_call(value: int, other: int, flag: bool, flip: bool) -> int:
    """Select between two existing values in a nested branch, or a task output."""
    if flag:
        if flip:
            selected = value
        else:
            selected = other
    else:
        selected = add(x=value, y=1)
    return selected


@graph
def nested_namespace(value: int, flag: bool, flip: bool) -> int:
    """Select a whole namespace through a nested branch; fields read the branch root."""
    if flag:
        if flip:
            pair = arithmetic_pair(x=value, y=1)
        else:
            pair = arithmetic_pair(x=value, y=2)
    else:
        pair = arithmetic_pair(x=value, y=3)
    return pair.sum


@graph
def nested_overwrite_missing_inner_else(value: int, flag: bool, flip: bool) -> int:
    """Overwrite a prior binding only when both flags take; otherwise keep it."""
    total = add(x=value, y=1)
    if flag:
        if flip:
            total = add(x=value, y=2)
    return total


@graph
def optional_second(flag: bool, value: int) -> int:
    if flag:
        chosen = add(x=value, y=0)
    else:
        chosen = task_module.maybe_add(x=value, flag=False)
    result = add(x=chosen + 1, y=0)
    return result


@graph
def optional_first(flag: bool, value: int) -> int:
    if flag:
        chosen = task_module.maybe_add(x=value, flag=False)
    else:
        chosen = add(x=value, y=0)
    result = add(x=chosen + 1, y=0)
    return result


@graph
def two_statement_arms(value: int, refine: bool) -> int:
    """Refine in two calls on one arm; `coarse` stays local to that arm."""
    if refine:
        coarse = add(x=value, y=1)
        total = add(x=coarse, y=10)
    else:
        total = add(x=value, y=2)
    return total


@graph
def three_statement_arms(value: int, flag: bool) -> dict[str, int]:
    """Assign three names in three statements on each arm; all three leave the branch."""
    if flag:
        first = add(x=value, y=1)
        second = add(x=first, y=1)
        third = add(x=second, y=1)
    else:
        first = add(x=value, y=10)
        second = add(x=first, y=10)
        third = add(x=second, y=10)
    return {'first': first, 'third': third}


@graph
def partial_prior_binding(value: int, flag: bool) -> dict[str, int]:
    """Rebind a prior name on one arm only; the other arm keeps the prior binding."""
    total = add(x=value, y=1)
    count = add(x=value, y=0)
    if flag:
        total = add(x=total, y=10)
        count = add(x=count, y=1)
    else:
        count = add(x=count, y=2)
    return {'total': total, 'count': count}


@graph
def joined_arm_types(value: int, flag: bool) -> int | float:
    """Assign an integer on one arm and a float on the other, each after a temporary."""
    if flag:
        scratch = add(x=value, y=1)
        total = add(x=scratch, y=1)
    else:
        scratch = add(x=value, y=2)
        total = half(x=scratch)
    return total


@graph
def elif_chain(value: int, low: bool, high: bool) -> int:
    """Apply the arm rule across an `elif` chain."""
    if low:
        scratch = add(x=value, y=1)
        total = add(x=scratch, y=1)
    elif high:
        total = add(x=value, y=10)
        total = add(x=total, y=10)
    else:
        total = add(x=value, y=100)
    return total


@graph
def nested_in_arm(value: int, flag: bool, flip: bool) -> int:
    """Run a loop and then a branch in one arm."""
    total = add(x=value, y=1)
    if flag:
        while is_positive(value=total):
            total = decrement(value=total)
        if flip:
            total = add(x=total, y=10)
        else:
            total = add(x=total, y=20)
    else:
        total = add(x=total, y=100)
    return total


@graph
def unpack_in_arm(value: int, flag: bool) -> int:
    """Unpack a namespace result in one arm; its fields stay inside that arm."""
    if flag:
        pair_sum, pair_product = arithmetic_pair(x=value, y=3)
        total = add(x=pair_sum, y=pair_product)
    else:
        total = add(x=value, y=2)
    return total


# rejected at lowering: `total` has no value when the `else` arm runs.
@graph
def partial_unbound(value: int, flag: bool) -> int:
    """Assign `total` on one arm only, without a prior binding, and use it after the branch."""
    if flag:
        total = add(x=value, y=1)
    else:
        _other = add(x=value, y=2)
    return total


# rejected at lowering: `total` has no value when no arm of the `elif` chain runs.
@graph
def elif_unbound(value: int, low: bool, high: bool) -> int:
    """End an `elif` chain without `else`, without a prior binding, and use the name after it."""
    if low:
        total = add(x=value, y=1)
    elif high:
        total = add(x=value, y=2)
    return total
