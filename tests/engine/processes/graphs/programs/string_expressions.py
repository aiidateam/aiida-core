###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""String declarations shared by the graph behavior suites.

Covers the supported string methods ``str.lower()`` and
``str.startswith(prefix)``: the ``check_label`` graph is the design-target example from
``docs/source/reference/graph_python.rst``, with ``check_prefix`` exercising the
single positional ``prefix`` form. ``lower_wire`` and
``startswith_wire`` expose the same expression steps over a graph input so scheduling and
checkpoint tests can hold the native result live without dispatching a producer task.
Members outside that set and invalid receivers run as ordinary Python inside a block;
ill-typed member calls live in `ill_typed`.
"""

from aiida.engine import graph, task
from tests.engine.processes.graphs.programs.tasks import add


@task
def read_label() -> str:
    """Return a mixed-case label to normalize in a graph expression."""
    return 'Ready'


@task
def is_ready(label: str) -> bool:
    """Decide whether a label already reads as ready."""
    return label == 'ready'


@task
def flag_ready(flag: bool) -> bool:
    """Store the result of a boolean expression."""
    return flag


@graph
def check_label() -> bool:
    """Normalize a produced label before deciding readiness."""
    produced = read_label()
    lowered: str = produced.lower()
    result = is_ready(label=lowered)
    return result


@graph
def check_prefix() -> bool:
    """Test a produced label against a positional prefix."""
    produced = read_label()
    matches: bool = produced.startswith('Re')
    result = flag_ready(flag=matches)
    return result


@graph
def lower_wire(value: str) -> bool:
    """Normalize a graph input so checkpoints can hold the native result."""
    result = is_ready(label=value.lower())
    return result


@graph
def startswith_wire(value: str) -> bool:
    """Test a graph input against a literal prefix."""
    result = flag_ready(flag=value.startswith('Re'))
    return result


@graph
def unknown_string_member() -> bool:
    """Call a string member that A did not register; it runs natively."""
    label = read_label()
    result = is_ready(label=label.format())
    return result


@graph
def lower_on_int(value: int) -> int:
    """Call `lower` on an integer; Python raises `AttributeError` at runtime."""
    result = add(x=value.lower(), y=0)  # type: ignore[attr-defined]
    return result


@graph
def lower_on_nullable(value: str | None) -> bool:
    """Call `lower` on a nullable receiver; a present string runs natively."""
    result = is_ready(label=value.lower())  # type: ignore[union-attr]
    return result


@task
def echo_text(text: str) -> str:
    """Return the formatted text as an output node."""
    return text


@graph
def string_pipeline(value: str, start: int | None) -> str:
    """Compose string methods with typed collection results and optional bounds."""
    parts = value.strip(None).split(maxsplit=2)
    normalized = '-'.join(parts).casefold().replace('!', '.')
    matches = normalized.startswith('ready', start, None)
    return echo_text(text=normalized if matches else '')


@graph
def string_tuple_prefix(value: str) -> bool:
    """Use a typed tuple returned by a member as the argument to another member."""
    result = flag_ready(flag=value.endswith('ready:set'.partition(':')))
    return result


@graph
def encoded_mapping_keys(values: dict[str, int]) -> int:
    """Join the keys of a mapping and pass the encoded string to an integer member."""
    return add(x=int.from_bytes(''.join(values).encode('ascii')), y=int.from_bytes(range(1, 2)))


@graph
def wrong_join_element(values: list[int]) -> str:
    """Join integers; Python raises `TypeError` at runtime."""
    result = echo_text(text=':'.join(values))  # type: ignore[arg-type]
    return result


@graph
def formatted_wire(value: str) -> str:
    """Compose registered methods and arithmetic inside a format string."""
    result = echo_text(text=f'{value.lower():s} {2 / 3:.2f}')
    return result


@graph
def dynamic_spec(value: str, spec: str) -> str:
    """Format with a spec computed at runtime natively."""
    result = echo_text(text=f'{value:{spec}}')
    return result


@graph
def incorrect_spec(value: str) -> str:
    """Format a string with a numeric spec; Python raises `ValueError` at runtime."""
    result = echo_text(text=f'{value:d}')
    return result
