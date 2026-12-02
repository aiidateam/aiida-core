###########################################################################
# Copyright (c), The AiiDA code. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Assignment expressions shared by the walrus behavior suites."""

from aiida.engine.processes.graphs.lowering import graph
from tests.engine.processes.graphs.programs.tasks import add, decrement, is_positive


@graph
def walrus_call(value: int) -> int:
    """Bind a task output with `:=` and reuse both wires."""
    doubled = (temp := add(x=value, y=value))
    return add(x=temp, y=doubled)


@graph
def walrus_branch(value: int) -> int:
    """Bind the branch test with `:=` and reuse it after the `if`."""
    if checked := is_positive(value=value):
        selected = add(x=value, y=1)
    else:
        selected = add(x=value, y=2)
    if checked:
        return add(x=selected, y=10)
    return selected


@graph
def walrus_while(value: int) -> int:
    """Re-evaluate a `:=` test every pass until the counter reaches zero."""
    total = value
    while go := is_positive(value=total):
        total = decrement(value=total)
    # `go` stays readable after the loop: the last pass bound it to false.
    if go:
        return add(x=total, y=1)
    return total


@graph
def walrus_argument(value: int) -> int:
    """Bind a call argument with `:=` and reuse it in a later argument."""
    return add(x=(temp := value), y=temp)


@graph
def walrus_inline(value: int) -> int:
    """Bind a wire inside inline arithmetic and reuse both names."""
    doubled = (temp := value) + value
    return add(x=temp, y=doubled)


@graph
def walrus_short_circuit(value: int, flag: bool) -> int:
    """Bind the taken side of `and` and reuse it after the `if`."""
    if (checked := is_positive(value=value)) and flag:
        first = add(x=value, y=1)
    else:
        first = add(x=value, y=2)
    if checked:
        return add(x=first, y=10)
    return first


@graph
def walrus_rejected_short_circuit(value: int, flag: bool) -> int:
    """Fail: a binding on the skipped side of `and` would be unbound."""
    ready = flag and (leaked := add(x=value, y=1))  # noqa: F841 - the skipped binding is rejected
    return add(x=value, y=leaked)


@graph
def walrus_rejected_conditional_arm(value: int, flag: bool) -> int:
    """Fail: a binding in a conditional arm would be unbound."""
    picked = value if flag else (leaked := add(x=value, y=1))  # noqa: F841 - the conditional binding is rejected
    return add(x=value, y=picked)


@graph
def walrus_rejected_element(values: list[int]) -> int:
    """Fail: per-item bindings are not wires."""
    picked = [(seen := item) for item in values]  # noqa: F841 - per-item bindings are rejected
    return add(x=1, y=2)


@graph
def walrus_rejected_rebind(value: int) -> int:
    """Fail: `:=` introduces a fresh name instead of rebinding."""
    temp = add(x=value, y=1)
    doubled = (temp := add(x=value, y=2))
    return add(x=temp, y=doubled)


@graph
def walrus_rejected_unpack(value: int) -> int:
    """Fail: an unpacking names every output of the call itself."""
    first, second = (both := add(x=value, y=1))  # noqa: RUF059 - the unpacking is rejected
    return add(x=first, y=second)


@graph
def walrus_rejected_arm_leak(value: int, flag: bool) -> int:
    """Fail: an arm binding is not visible after the `if`."""
    if flag:
        selected = (leaked := add(x=value, y=1))
    else:
        selected = add(x=value, y=2)
    return add(x=selected, y=leaked)
