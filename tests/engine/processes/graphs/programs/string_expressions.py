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
The remaining declarations are rejected at build time: an unregistered member, extra or
missing arguments, a non-string or nullable receiver, and a mistyped ``prefix``.
"""

from aiida.engine.processes.graphs.lowering import graph, task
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
    return is_ready(label=read_label().lower())


@graph
def check_prefix() -> bool:
    """Test a produced label against a positional prefix."""
    return flag_ready(flag=read_label().startswith('Re'))


@graph
def lower_wire(value: str) -> bool:
    """Normalize a graph input so checkpoints can hold the native result."""
    return is_ready(label=value.lower())


@graph
def startswith_wire(value: str) -> bool:
    """Test a graph input against a literal prefix."""
    return flag_ready(flag=value.startswith('Re'))


@graph
def unknown_string_member() -> bool:
    """Reject string members outside the registry."""
    return is_ready(label=read_label().format())


@graph
def lower_with_argument() -> bool:
    """Reject arguments to the nullary ``lower`` member."""
    return is_ready(label=read_label().lower('x'))


@graph
def lower_on_int(value: int) -> int:
    """Reject a non-string receiver for ``lower``."""
    return add(x=value.lower(), y=0)  # type: ignore[attr-defined]


@graph
def lower_on_nullable(value: str | None) -> bool:
    """Reject a nullable receiver: the member must accept every declared alternative."""
    return is_ready(label=value.lower())  # type: ignore[union-attr]


@graph
def startswith_missing_prefix() -> bool:
    """Reject a ``startswith`` call without its required prefix."""
    return flag_ready(flag=read_label().startswith())


@graph
def startswith_keyword_prefix() -> bool:
    """Reject a keyword ``prefix``: it is positional-only."""
    return flag_ready(flag=read_label().startswith(prefix='Re'))


@graph
def startswith_wrong_prefix_type(value: int) -> bool:
    """Reject a ``prefix`` argument without the declared string type."""
    return flag_ready(flag=read_label().startswith(value))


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
    return flag_ready(flag=value.endswith('ready:set'.partition(':')))


@graph
def encoded_mapping_keys(values: dict[str, int]) -> int:
    """Join the keys of a mapping and pass the encoded string to an integer member."""
    return add(x=int.from_bytes(''.join(values).encode('ascii')), y=int.from_bytes(range(1, 2)))


@graph
def wrong_join_element(values: list[int]) -> str:
    """Reject an iterable whose element type is incompatible with join."""
    return echo_text(text=':'.join(values))  # type: ignore[arg-type]


@graph
def formatted_wire(value: str) -> str:
    """Compose registered methods and arithmetic inside a format string."""
    return echo_text(text=f'{value.lower():s} {2 / 3:.2f}')


@graph
def dynamic_spec(value: str, spec: str) -> str:
    """Reject a format spec computed at runtime."""
    return echo_text(text=f'{value:{spec}}')


@graph
def incorrect_spec(value: str) -> str:
    """Reject a numeric format for a string operand."""
    return echo_text(text=f'{value:d}')
