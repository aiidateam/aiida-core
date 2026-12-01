###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Scalar batch 2 declarations: mixed `bool + int`, strings, builtins, and `bytes`.

Each graph computes one inline value and passes it to an explicit task argument.
Graphs never return computed values directly: only task outputs carry provenance.
"""

from aiida.engine.processes.graphs.lowering import graph, task
from aiida.orm import Str
from tests.engine.processes.graphs.programs.scalar_batch2_tasks import echo_float


@task
def echo_int(value: int) -> int:
    """Return one integer, recording the inline value as task provenance."""
    return value


@graph
def bool_add_left(flag: bool, x: int) -> int:
    """Inline `bool + int` in either order, counting `True` as `1`."""
    return echo_int(value=flag + x)


@graph
def bool_add_right(x: int, flag: bool) -> int:
    """Inline `int + bool` with the flag on the right."""
    total = x + flag
    return echo_int(value=total)


@graph
def bool_add_both(first: bool, second: bool) -> int:
    """Inline `bool + bool` counting each `True` as `1`."""
    return echo_int(value=first + second)


@graph
def bool_add_literal(flag: bool) -> int:
    """Inline `True + x` with a boolean literal."""
    return echo_int(value=True + flag)


# Rejected at build time: the message after the colon is matched by the suite.


@graph
def reject_bool_float(flag: bool, x: float) -> float:
    """`bool` mixes only with `int`, not `float`."""
    return echo_float(value=flag + x)  # type: ignore[operator]


@graph
def reject_bool_sub(flag: bool, x: int) -> int:
    """Only addition mixes `bool` with numbers."""
    return echo_int(value=flag - x)  # type: ignore[operator]


@task
def echo_str(value: str) -> str:
    """Return one string, recording the inline value as task provenance."""
    return value


@graph
def concat_wires(first: str, second: str) -> str:
    """Inline `str + str` passed to an explicit task."""
    return echo_str(value=first + second)


@graph
def concat_literal(name: str) -> str:
    """Inline concatenation mixing a literal with a wire."""
    greeting = 'hello, ' + name
    return echo_str(value=greeting)


@graph
def concat_orm(first: Str, second: str) -> str:
    """Inline concatenation mixing `Str` and `str` operands."""
    return echo_str(value=first + second)


# Rejected at build time for concatenation: the message after the colon is matched by the suite.


@graph
def reject_str_int(name: str, x: int) -> str:
    """`str` concatenates only with `str`."""
    return echo_str(value=name + x)  # type: ignore[operator]


@graph
def reject_str_sub(first: str, second: str) -> str:
    """Only `+` concatenates strings."""
    return echo_str(value=first - second)  # type: ignore[operator]


@graph
def lower_wire(name: str) -> str:
    """Inline `str.lower()` passed to an explicit task."""
    lowered = name.lower()
    return echo_str(value=lowered)


@graph
def lower_literal() -> str:
    """Inline `str.lower()` over a literal."""
    return echo_str(value='HeLLo'.lower())


@graph
def lower_concat(first: str, second: str) -> str:
    """Inline `lower()` results concatenating without extra steps."""
    return echo_str(value=first.lower() + second.lower())


@graph
def lower_orm(name: Str) -> str:
    """Inline `lower()` over a `Str` wire."""
    return echo_str(value=name.lower())


# Rejected at build time for `lower`: the message after the colon is matched by the suite.


@graph
def reject_lower_args(name: str) -> str:
    """`lower()` takes no arguments."""
    return echo_str(value=name.lower('x'))  # type: ignore[arg-type]


@graph
def reject_lower_int(x: int) -> str:
    """`lower()` reads strings, not numbers."""
    return echo_str(value=x.lower())  # type: ignore[attr-defined]


@graph
def reject_lower_direct(name: str) -> str:
    """Computed strings are not stored nodes, so graphs cannot return them directly."""
    return name.lower()  # type: ignore[return-value]


@task
def echo_bool(value: bool) -> bool:
    """Return one boolean, recording the inline check as task provenance."""
    return value


@graph
def startswith_wire(name: str, prefix: str) -> bool:
    """Inline `str.startswith(prefix)` passed to an explicit task."""
    return echo_bool(value=name.startswith(prefix))


@graph
def startswith_literal(name: str) -> bool:
    """Inline `startswith` with a literal prefix."""
    matched = name.startswith('hello')
    return echo_bool(value=matched)


@graph
def startswith_lowered(name: str) -> bool:
    """Inline `startswith` over a lowered wire."""
    return echo_bool(value=name.lower().startswith('hello'))


@graph
def choose_by_prefix(name: str, prefix: str) -> int:
    """Branch directly on an inline `startswith` check."""
    if name.startswith(prefix):
        chosen = echo_int(value=1)
    else:
        chosen = echo_int(value=2)
    return chosen


@graph
def negated_startswith(name: str, prefix: str) -> bool:
    """Inline `not` over a `startswith` check."""
    return echo_bool(value=not name.startswith(prefix))


# Rejected at build time for `startswith`: the message after the colon is matched by the suite.


@graph
def reject_startswith_arity(name: str) -> bool:
    """`startswith` takes one prefix."""
    return echo_bool(value=name.startswith())  # type: ignore[arg-type]


@graph
def reject_startswith_int(name: str, count: int) -> bool:
    """`startswith` reads strings, not numbers."""
    return echo_bool(value=name.startswith(count))  # type: ignore[arg-type]


@graph
def reject_startswith_direct(name: str, prefix: str) -> bool:
    """Computed booleans are not stored nodes, so graphs cannot return them directly."""
    return name.startswith(prefix)  # type: ignore[return-value]


@graph
def format_padded(count: int) -> str:
    """Inline `f'{count:04d}'` passed to an explicit task."""
    return echo_str(value=f'{count:04d}')


@graph
def format_mixed(name: str, count: int, ratio: float, flag: bool) -> str:
    """Inline f-string mixing `str`, `int`, `float`, and `bool` fields."""
    label = f'{name}-{count}-{ratio:.2f}-{flag}'
    return echo_str(value=label)


@graph
def format_concat(count: int) -> str:
    """Inline f-string concatenating with a literal."""
    return echo_str(value=f'{count:04d}' + '.txt')


@graph
def format_lowered(name: str) -> str:
    """Inline f-string over a `lower()` call."""
    return echo_str(value=f'{name.lower()}!')


@graph
def format_plain(name: str, count: int) -> str:
    """Inline f-string with default specs."""
    return echo_str(value=f'{name}{count}')


# Rejected at build time for f-strings: the message after the colon is matched by the suite.


@graph
def reject_format_conversion(count: int) -> str:
    """Conversions never run inline."""
    return echo_str(value=f'{count!r}')


@graph
def reject_format_spec(count: int) -> str:
    """Unknown specs never run inline."""
    return echo_str(value=f'{count:>10}')


@graph
def reject_format_none(value: None) -> str:
    """Only scalars interpolate."""
    return echo_str(value=f'{value}')  # type: ignore[f-string-type]


@graph
def reject_format_direct(count: int) -> str:
    """Computed strings are not stored nodes, so graphs cannot return them directly."""
    return f'{count:04d}'  # type: ignore[return-value]


@graph
def len_str(name: str) -> int:
    """Inline `len(str)` passed to an explicit task."""
    return echo_int(value=len(name))


@graph
def len_list(values: list[int]) -> int:
    """Inline `len(list)` passed to an explicit task."""
    total = len(values)
    return echo_int(value=total)


@graph
def len_nested(values: list[int]) -> int:
    """Inline `len()` nested inside arithmetic."""
    return echo_int(value=len(values) + 1)


@graph
def len_lowered(name: str) -> int:
    """Inline `len()` over a `lower()` result."""
    return echo_int(value=len(name.lower()))


@graph
def len_float_list(values: list[float]) -> int:
    """Inline `len()` over a `list[float]` input."""
    return echo_int(value=len(values))


# Rejected at build time for `len`: the message after the colon is matched by the suite.


@graph
def reject_len_arity(values: list[int]) -> int:
    """`len()` takes one value."""
    return echo_int(value=len(values, 0))  # type: ignore[arg-type]


@graph
def reject_len_int(x: int) -> int:
    """`len()` reads `str` or `list`, not numbers."""
    return echo_int(value=len(x))  # type: ignore[arg-type]


@graph
def reject_len_direct(values: list[int]) -> int:
    """Computed integers are not stored nodes, so graphs cannot return them directly."""
    return len(values)  # type: ignore[return-value]


@graph
def abs_wire(x: int) -> int:
    """Inline `abs(int)` passed to an explicit task."""
    return echo_int(value=abs(x))


@graph
def abs_nested(x: int) -> int:
    """Inline `abs()` nested inside arithmetic."""
    return echo_int(value=abs(x) + 1)


@graph
def abs_compared(x: int) -> bool:
    """Inline `abs()` inside a comparison."""
    return echo_bool(value=abs(x) > 1)


# Rejected at build time for `abs`: the message after the colon is matched by the suite.


@graph
def reject_abs_float(x: float) -> int:
    """`abs()` reads `int`, not `float`."""
    return echo_int(value=abs(x))  # type: ignore[arg-type]


@graph
def reject_abs_bool(flag: bool) -> int:
    """`abs()` reads `int`, not `bool`."""
    return echo_int(value=abs(flag))  # type: ignore[arg-type]


@graph
def reject_abs_direct(x: int) -> int:
    """Computed integers are not stored nodes, so graphs cannot return them directly."""
    return abs(x)  # type: ignore[return-value]


@graph
def sum_ints(values: list[int]) -> int:
    """Inline `sum(list[int])` passed to an explicit task."""
    return echo_int(value=sum(values))


@graph
def sum_floats(values: list[float]) -> float:
    """Inline `sum(list[float])` passed to an explicit task."""
    return echo_float(value=sum(values))


@graph
def sum_start(values: list[int], start: int) -> int:
    """Inline `sum()` with an explicit start."""
    total = sum(values, start)
    return echo_int(value=total)


@graph
def sum_mapped(values: list[int]) -> int:
    """Inline `sum()` over an earlier map."""
    mapped = [value * 2 for value in values]
    return echo_int(value=sum(mapped))


@graph
def sum_nested(values: list[int]) -> int:
    """Inline `sum()` nested inside arithmetic."""
    return echo_int(value=sum(values) + 1)


# Rejected at build time for `sum`: the message after the colon is matched by the suite.


@graph
def reject_sum_task(value: int) -> int:
    """`sum()` aggregates lists, not task outputs."""
    summed = echo_int(value=value)
    return echo_int(value=sum(summed))  # type: ignore[arg-type]


@graph
def reject_sum_start_type(values: list[int], start: float) -> int:
    """An `int` sum takes an `int` start."""
    return echo_int(value=sum(values, start))  # type: ignore[arg-type]


@graph
def reject_sum_direct(values: list[int]) -> int:
    """Computed numbers are not stored nodes, so graphs cannot return them directly."""
    return sum(values)  # type: ignore[return-value]


@task
def byte_length(value: bytes) -> int:
    """Return the length of checkpointed bytes, recording the bytes as task provenance."""
    return len(value)


@graph
def encode_utf8(text: str) -> int:
    """Inline `bytes(text, 'utf-8')` passed to a checkpoint-only task input."""
    return byte_length(value=bytes(text, 'utf-8'))


@graph
def encode_ascii(text: str) -> int:
    """Inline `bytes()` with the `ascii` encoding."""
    encoded = bytes(text, 'ascii')
    return byte_length(value=encoded)


@graph
def encode_lowered(name: str) -> int:
    """Inline `bytes()` over a `lower()` result."""
    return byte_length(value=bytes(name.lower(), 'utf8'))


# Rejected at build time for `bytes`: the message after the colon is matched by the suite.


@graph
def reject_bytes_encoding(text: str) -> int:
    """Only allowlisted encodings run inline."""
    return byte_length(value=bytes(text, 'utf-16'))


@graph
def reject_bytes_wire(text: str, encoding: str) -> int:
    """The encoding is known at build time, so it cannot be a wire."""
    return byte_length(value=bytes(text, encoding))


@graph
def reject_bytes_int(count: int) -> int:
    """`bytes()` encodes strings, not numbers."""
    return byte_length(value=bytes(count, 'utf-8'))  # type: ignore[arg-type]


@graph
def reject_bytes_direct(text: str) -> bytes:
    """Checkpointed bytes are not stored nodes, so graphs cannot return them directly."""
    return bytes(text, 'utf-8')  # type: ignore[return-value]
