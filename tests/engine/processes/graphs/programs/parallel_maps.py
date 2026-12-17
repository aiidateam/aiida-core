###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Tasks and graphs shared by the `parallel_map` behavior suite.

Tasks take and return plain values or owned containers; graphs map unary
tasks and nested graphs over `DataList`/`DataDict` and typed `list[T]`/`dict[str, T]`
wires, including empty and task-produced collections, downstream chaining, and
invalid declarations.
"""

import enum
import typing as t

from aiida.engine import PortModel, WorkChain, calcfunction, dataflow, graph, parallel_map, task
from aiida.engine.processes.ports import InputPort
from aiida.orm import DataDict, DataList, Str
from aiida.orm.nodes.data.int import Int
from tests.engine.processes.graphs.programs import results
from tests.engine.processes.graphs.programs.calcjobs import add_calc
from tests.engine.processes.graphs.programs.tasks import decrement, is_positive


@task
def increment(x: int) -> int:
    """Add one to the input."""
    return x + 1


@task
def double(x: int) -> int:
    """Double the input."""
    return 2 * x


@task
def explode_on_two(x: int) -> int:
    """Fail when the element is two, for failure propagation."""
    if x == 2:
        raise ValueError('deliberately failed')
    return x + 1


@graph
def map_typed_list(values: list[int]) -> list[int]:
    """Map a task over a typed native list input."""
    return parallel_map(increment, values)


@graph
def map_typed_mapping(values: dict[str, int]) -> dict[str, int]:
    """Map a task over a typed native mapping input, keeping keys."""
    return parallel_map(increment, values)


@graph
def map_mistyped_members(values: list[str]) -> DataList:
    """Map an `int` task over `str` members; rejected at the member check."""
    return parallel_map(increment, values)


@task
def words() -> list[str]:
    """Return text members."""
    return ['a', 'b']


@graph
def map_mistyped_task_members() -> DataList:
    """Map an `int` task over a task's `str` members; rejected at the member check."""
    text = words()
    return parallel_map(increment, text)


@task
def increment_keyword_only(*, x: int) -> int:
    """Add one to an input that binds only by name."""
    return x + 1


@graph
def map_keyword_only_list(values: list[int]) -> list[int]:
    """Map a keyword-only task over a typed native list."""
    return parallel_map(increment_keyword_only, values)  # type: ignore[arg-type]


@graph
def map_keyword_only_mapping(values: dict[str, int]) -> dict[str, int]:
    """Map a keyword-only task over a typed native mapping."""
    return parallel_map(increment_keyword_only, values)  # type: ignore[arg-type]


@graph
def map_result_task(values: list[int]) -> DataList:
    """Map a task declaring failures with `Result`; rejected."""
    return parallel_map(results.undeclared_error, values)


@graph
def map_untyped_native_list(values: list) -> DataList:
    """Map over a native list without a member type; rejected."""
    return parallel_map(increment, values)


@graph
def map_untyped_native_mapping(values: dict) -> DataDict:
    """Map over a native mapping without a member type; rejected."""
    return parallel_map(increment, values)


@task
def stringify(x: int | str) -> str:
    """Accept either member type of one collection."""
    return str(x)


@graph
def map_member_union(values: list[int | str]) -> list[str]:
    """Map a list whose member type is a union."""
    return parallel_map(stringify, values)


@graph
def map_native_list_union(values: list[int] | list[str]) -> DataList:
    """Map over two native alternatives with the same outer type; rejected."""
    return parallel_map(increment, values)


@graph
def map_owned_native_union(values: DataDict | dict[str, int]) -> DataDict:
    """Map over a union of an owned and a native mapping; rejected."""
    return parallel_map(increment, values)


@graph
def map_cross_kind_union(values: list[int] | dict[str, int]) -> DataList:
    """Map over a union with no single result container kind; rejected."""
    return parallel_map(increment, values)


@graph
def map_optional_collection(values: list[int] | None) -> DataList:
    """Map over a possibly absent collection; rejected."""
    return parallel_map(increment, values)


@graph
def map_noncollection_union(values: list[int] | int) -> DataList:
    """Map over a union with a noncollection alternative; rejected."""
    return parallel_map(increment, values)


@graph
def map_unknown_union_alternative(values: DataList | t.Any) -> DataList:
    """Map over a union whose inferred types keep only the owned container; rejected."""
    return parallel_map(increment, values)


@task
def either_native_list(x: int) -> list[int] | list[str]:
    """Return one of two whole-list alternatives."""
    return [x] if x > 0 else [str(x)]


@graph
def map_union_output(x: int) -> DataList:
    """Map over a task output declared as a union of whole lists; rejected."""
    values = either_native_list(x=x)
    return parallel_map(increment, values)


@task
def maybe_increment(x: int) -> int | None:
    """Omit the single result for one element."""
    return None if x == 2 else x + 1


@graph
def map_optional_output(values: DataList) -> DataList:
    """Map a callable that may omit its result."""
    return parallel_map(maybe_increment, values)


@task
def pack_three(a: int, b: int, c: int) -> DataList:
    """Pack three integers as an owned list."""
    return DataList([Int(a), Int(b), Int(c)])


@task
def total(values: DataList) -> int:
    """Sum the owned integers."""
    assert isinstance(values, DataList)
    return sum(member.value for member in values)


@task
def map_increment_0(x: int) -> int:
    """Add a hundred; the name collides with the first `map_increment` item label."""
    return x + 100


@task
def map_increment_collect(x: int) -> int:
    """Add a thousand; the name collides with the `map_increment` collector label."""
    return x + 1000


@task
def map_increment_collect_map(x: int) -> int:
    """Add ten thousand; the name collides with the first fallback `map_increment` collector label."""
    return x + 10000


@calcfunction
def create_incremented(x: Int) -> Int:
    """Create the incremented input, so a `WorkChain` can return it."""
    return Int(x.value + 1)


@calcfunction
def create_text(x: Int) -> Str:
    """Create a mistyped output, so a `WorkChain` can return it."""
    return Str(str(x.value))


def reject_negative(value: Int, port: InputPort) -> str | None:
    """Reject a correctly typed value that the callee cannot use."""
    return f'{port.name} must be nonnegative' if value.value < 0 else None


class NonnegativeWorkChain(WorkChain):
    """Validate its input with a custom port validator before incrementing it."""

    @classmethod
    def define(cls, spec) -> None:
        super().define(spec)
        spec.input('x', valid_type=Int, validator=reject_negative)
        spec.output('result', valid_type=Int)
        spec.outline(cls.produce)

    def produce(self) -> None:
        """Return the incremented input."""
        self.out('result', create_incremented(self.inputs.x))


nonnegative_chain = task(NonnegativeWorkChain)


class DropSecondWorkChain(WorkChain):
    """Omit the declared output when the element is two, failing that map item."""

    @classmethod
    def define(cls, spec) -> None:
        super().define(spec)
        spec.input('x', valid_type=Int)
        spec.outputs.dynamic = True
        spec.outline(cls.produce)

    def produce(self):
        """Return the incremented input, except for the element under test."""
        if self.inputs.x.value == 2:
            return
        self.out('result', create_incremented(self.inputs.x))


drop_second_chain = task(DropSecondWorkChain, outputs={'result': Int})


class MistypeSecondWorkChain(WorkChain):
    """Return the wrong node type when the element is two, failing that map item."""

    @classmethod
    def define(cls, spec) -> None:
        super().define(spec)
        spec.input('x', valid_type=Int)
        spec.outputs.dynamic = True
        spec.outline(cls.produce)

    def produce(self):
        """Return the incremented input, mistyped for the element under test."""
        if self.inputs.x.value == 2:
            self.out('result', create_text(self.inputs.x))
        else:
            self.out('result', create_incremented(self.inputs.x))


mistype_second_chain = task(MistypeSecondWorkChain, outputs={'result': Int})


@task
def empty_list() -> DataList:
    """Return an empty owned list."""
    return DataList()


@task
def empty_mapping() -> DataDict:
    """Return an empty owned mapping."""
    return DataDict()


@task
def two_inputs(x: int, y: int) -> int:
    """Take two inputs; mapping it is rejected as non-unary."""
    return x + y


class Pair(PortModel):
    """Two named outputs; mapping it is rejected as multi-output."""

    first: int
    second: int


@task
def pair_outputs(x: int) -> Pair:
    """Return two named outputs."""
    return Pair(first=x, second=x)


@task
def no_output(x: int) -> None:
    """Return nothing; mapping it is rejected as missing an output."""
    return None


@graph
def add_one(x: int) -> int:
    """Add one inside a nested graph."""
    return increment(x=x)


@graph
def double_graph(x: int) -> int:
    """Double inside a nested graph."""
    return double(x=x)


@graph
def two_step(x: int) -> int:
    """Add one and then double, so mapping exercises a multi-step graph."""
    incremented = increment(x=x)
    return double(x=incremented)


@graph
def map_two_step(values: DataList) -> DataList:
    """Map a two-step graph over an owned list."""
    return parallel_map(two_step, values)


@graph
def inner_map(values: DataList) -> DataList:
    """Map a task over an owned list; itself the callable of an outer map."""
    return parallel_map(increment, values)


@graph
def map_of_maps(nested: DataList) -> DataList:
    """Map a graph that itself maps, over a list of lists."""
    return parallel_map(inner_map, nested)


@graph
def map_list(values: DataList) -> DataList:
    """Map a task over an owned list."""
    return parallel_map(increment, values)


@graph
def map_nonnegative_chain(values: DataList) -> DataList:
    """Map a work chain with a custom port validator over an owned list."""
    return parallel_map(nonnegative_chain, values)


@graph
def map_mapping(values: DataDict) -> DataDict:
    """Map a task over owned mapping values, keeping keys."""
    return parallel_map(increment, values)


@graph
def map_nested(values: DataList) -> DataList:
    """Map a nested graph over an owned list."""
    return parallel_map(add_one, values)


@graph
def map_computed(a: int, b: int, c: int) -> DataList:
    """Map over a task-produced list."""
    packed = pack_three(a=a, b=b, c=c)
    return parallel_map(double, packed)


@graph
def map_in_dataflow(values: DataList, x: int) -> DataList:
    """Map inside a `dataflow()` block beside an independent task."""
    with dataflow():
        mapped = parallel_map(increment, values)
        other = double(x=x)  # noqa: F841
    return mapped


@graph
def map_chained(values: DataList) -> int:
    """Map over a list and consume the result in a downstream task."""
    mapped = parallel_map(increment, values)
    return total(values=mapped)


@task
def make_int(x: int) -> Int:
    """Return an owned node for a native input."""
    return Int(x + 1)


@task
def either_int_or_node(x: int) -> int | Int:
    """Return a native value or a node, depending on the element."""
    return Int(x) if x < 0 else x


@task
def untyped_return(x: int) -> t.Any:
    """Return a value without a declared return type."""
    return x + 1


@graph
def map_typed_to_text(values: list[int]) -> list[str]:
    """Map a native list to text, changing the member type."""
    return parallel_map(stringify, values)


class Color(enum.Enum):
    """A plain enum whose members cannot be stored in a native container."""

    RED = 1
    GREEN = 2


class Shade(str, enum.Enum):
    """A string enum whose members store as plain strings."""

    DARK = 'dark'


@task
def paint(x: int) -> Color:
    """Return a plain enum member for every input."""
    return Color.RED if x else Color.GREEN


@task
def paint_list(x: int) -> list[Color]:
    """Return a native list of plain enum members."""
    return [Color.RED]


@task
def paint_or_count(x: int) -> Color | int:
    """Return a plain enum member or a plain count."""
    return Color.RED if x else 0


@task
def shade(x: int) -> Shade:
    """Return a string enum member for every input."""
    return Shade.DARK


@graph
def color_of(x: int) -> Color:
    """Return a plain enum member as a graph output."""
    return paint(x=x)


@graph
def map_typed_to_color(values: list[int]) -> list[Color]:
    """Map a native list to plain enum members; rejected for a native result."""
    return parallel_map(paint, values)


@graph
def map_typed_mapping_to_color(values: dict[str, int]) -> dict[str, Color]:
    """Map a native mapping to plain enum members; rejected for a native result."""
    return parallel_map(paint, values)


@graph
def map_typed_to_color_list(values: list[int]) -> list[list[Color]]:
    """Map a native list to lists of plain enum members; rejected for a native result."""
    return parallel_map(paint_list, values)


@graph
def map_typed_mapping_to_color_list(values: dict[str, int]) -> dict[str, list[Color]]:
    """Map a native mapping to lists of plain enum members; rejected for a native result."""
    return parallel_map(paint_list, values)


@graph
def map_typed_to_color_or_count(values: list[int]) -> list[Color | int]:
    """Map a native list to a union including a plain enum; rejected for a native result."""
    return parallel_map(paint_or_count, values)


@graph
def map_typed_graph_to_color(values: list[int]) -> list[Color]:
    """Map a native list with a graph returning plain enum members; rejected for a native result."""
    return parallel_map(color_of, values)


@graph
def map_typed_to_shade(values: list[int]) -> list[Shade]:
    """Map a native list to string enum members, stored as plain strings."""
    return parallel_map(shade, values)


@graph
def map_owned_to_color(values: DataList) -> DataList:
    """Map an owned list to plain enum members, keeping the owned result."""
    return parallel_map(paint, values)


@task
def sum_values(values: list[int]) -> int:
    """Sum a native list of integers."""
    return sum(values)


@graph
def map_typed_in_loop(values: list[int], rounds: int) -> list[int]:
    """Rebind a native map result inside a loop body."""
    mapped = parallel_map(increment, values)
    while is_positive(value=rounds):
        mapped = parallel_map(increment, values)
        rounds = decrement(value=rounds)
    return mapped


@graph
def map_typed_then_sum(values: list[int]) -> int:
    """Map a native list and feed the native result to a downstream task."""
    mapped = parallel_map(increment, values)
    return sum_values(values=mapped)


@graph
def map_native_to_owned(values: list[int]) -> DataList:
    """Map a native list to owned nodes, keeping the owned result."""
    return parallel_map(make_int, values)


@graph
def map_mixed_return(values: list[int]) -> DataList:
    """Map a callable returning native values and nodes; rejected."""
    return parallel_map(either_int_or_node, values)


@graph
def map_unresolved_return(values: list[int]) -> DataList:
    """Map a callable without a declared return type; rejected."""
    return parallel_map(untyped_return, values)


@graph
def inner_typed_map(values: list[int]) -> list[int]:
    """Map a task over a native list; itself the callable of an outer native map."""
    return parallel_map(increment, values)


@graph
def map_of_typed_maps(nested: list[list[int]]) -> list[list[int]]:
    """Map a native-mapping graph over a list of native lists."""
    return parallel_map(inner_typed_map, nested)


@graph
def map_empty_list() -> DataList:
    """Map over a task-produced empty list."""
    empty = empty_list()
    return parallel_map(increment, empty)


@graph
def map_empty_mapping() -> DataDict:
    """Map over a task-produced empty mapping."""
    empty = empty_mapping()
    return parallel_map(increment, empty)


@graph
def map_empty_input(values: DataList) -> DataList:
    """Map over an empty list graph input."""
    return parallel_map(increment, values)


@graph
def map_fails(values: DataList) -> DataList:
    """Map a task that fails on one element."""
    return parallel_map(explode_on_two, values)


@graph
def map_fails_mapping(values: DataDict) -> DataDict:
    """Map a task that fails on one value of a mapping."""
    return parallel_map(explode_on_two, values)


@graph
def map_avoids_placement_names(values: DataList, x: int) -> DataList:
    """Map beside ordinary placements named like the default item and collector labels."""
    first = map_increment_0(x=x)
    second = map_increment_collect(x=first)  # noqa: F841
    return parallel_map(increment, values)


@graph
def map_avoids_collector_fallbacks(values: DataList, x: int) -> DataList:
    """Map beside ordinary placements named like the collector label and its first fallback."""
    first = map_increment_collect(x=x)
    second = map_increment_collect_map(x=first)  # noqa: F841
    return parallel_map(increment, values)


@graph
def map_missing_workchain_output(values: DataList) -> DataList:
    """Map a `WorkChain` omitting its declared output for one element."""
    return parallel_map(drop_second_chain, values)


@graph
def map_mistyped_workchain_output(values: DataList) -> DataList:
    """Map a `WorkChain` mistyping its declared output for one element."""
    return parallel_map(mistype_second_chain, values)


@graph
def map_keyword(values: DataList) -> DataList:
    """Map with keyword arguments."""
    return parallel_map(func=increment, values=values)


@graph
def map_mixed_binding(values: DataList) -> DataList:
    """Map with the callable positionally and the collection by keyword."""
    return parallel_map(increment, values=values)


@graph
def map_func_twice(values: DataList) -> DataList:
    """Pass the callable positionally and by keyword; rejected as a duplicate."""
    return parallel_map(increment, func=increment)  # type: ignore[call-overload]


@graph
def map_unknown_keyword(values: DataList) -> DataList:
    """Misspell the collection keyword; rejected naming the keyword."""
    return parallel_map(increment, value=values)  # type: ignore[call-overload]


@graph
def identity(x: int) -> int:
    """Return the input unchanged."""
    return x


@graph
def nested_identity(x: int) -> int:
    """Return the input unchanged through a nested graph."""
    return identity(x=x)


@graph
def map_identity_typed(values: list[int]) -> list[int]:
    """Map a pass-through graph over native members, which arrive as fresh nodes."""
    return parallel_map(identity, values)


@graph
def map_identity_owned(values: DataList) -> DataList:
    """Map a pass-through graph over owned members; rejected."""
    return parallel_map(identity, values)


@graph
def map_nested_identity_owned(values: DataDict) -> DataDict:
    """Map a nested pass-through graph over owned members; rejected."""
    return parallel_map(nested_identity, values)


@task(helper=True)
def helper_increment(x: int) -> int:
    """Add one in the graph interpreter; mapping it is rejected."""
    return x + 1


@graph
def map_helper(values: DataList) -> DataList:
    """Map a helper task; rejected as not dispatchable."""
    return parallel_map(helper_increment, values)


@graph
def map_bound(values: DataList) -> DataList:
    """Map a `bind()`-configured task through a local name; rejected."""
    renamed = increment.bind(alias='renamed')
    return parallel_map(renamed, values)


@graph
def map_partial(values: DataList, y: int) -> DataList:
    """Map a `partial()`-configured task through a local name; rejected."""
    fixed = partial(two_inputs, y=y)  # type: ignore[name-defined] # noqa: F821
    return parallel_map(fixed, values)


@graph
def map_bound_inline(values: DataList) -> DataList:
    """Map a `bind()` call expression; rejected as not a declaration name."""
    return parallel_map(increment.bind(alias='renamed'), values)


@graph
def map_lambda(values: DataList) -> DataList:
    """Map a lambda; rejected as not a declaration name."""
    return parallel_map(lambda x: x, values)


@graph
def map_calcjob(values: DataList) -> DataList:
    """Map a `CalcJob` task; rejected."""
    return parallel_map(add_calc, values)


@graph
def map_literal(values: DataList) -> DataList:
    """Map over a literal list; rejected."""
    return parallel_map(increment, [1, 2])


@graph
def map_slice(values: list[int]) -> DataList:
    """Map over a slice expression; rejected as a plain value."""
    tail = values[1:]
    return parallel_map(increment, tail)


@graph
def map_comprehension(values: list[int]) -> DataList:
    """Map over a comprehension; rejected as a plain value."""
    squares = [x * x for x in values]
    return parallel_map(increment, squares)


@task(helper=True)
def helper_mapping(x: int) -> dict[str, int]:
    """Return a mapping in the graph interpreter."""
    return {'x': x}


@graph
def map_helper_collection(x: int) -> DataDict:
    """Map over a helper result; rejected as a plain value."""
    mapping = helper_mapping(x=x)
    return parallel_map(increment, mapping)


@graph
def map_namespace(x: int) -> DataList:
    """Map over a namespace result; rejected."""
    pair = pair_outputs(x=x)
    return parallel_map(increment, pair)  # type: ignore[call-overload]


@graph
def map_spread(values: DataList) -> DataList:
    """Spread keyword arguments; rejected."""
    return parallel_map(**{'func': increment, 'values': values})


@graph
def map_too_many(values: DataList) -> DataList:
    """Pass a third positional argument; rejected."""
    return parallel_map(increment, values, values)  # type: ignore[call-overload]


@graph
def map_shadowed_by_input(values: DataList, parallel_map: int) -> DataList:
    """Call a graph input named `parallel_map`; never lowered as a map."""
    return parallel_map(increment, values)  # type: ignore[operator]


@graph
def map_two_inputs(values: DataList) -> DataList:
    """Map a two-input task; rejected as non-unary."""
    return parallel_map(two_inputs, values)


@graph
def map_pair_outputs(values: DataList) -> DataList:
    """Map a two-output task; rejected as multi-output."""
    return parallel_map(pair_outputs, values)


@graph
def map_no_output(values: DataList) -> DataList:
    """Map a task without outputs; rejected as missing an output."""
    return parallel_map(no_output, values)


@graph
def map_plain_function(values: DataList) -> DataList:
    """Map an undecorated built-in; rejected as unregistered."""
    return parallel_map(len, values)


@graph
def map_unknown(values: DataList) -> DataList:
    """Map an unknown name; rejected as unresolvable."""
    return parallel_map(not_a_task, values)  # type: ignore[name-defined] # noqa: F821


@graph
def map_bad_collection(x: int) -> DataList:
    """Map over an integer; rejected as not a container."""
    return parallel_map(increment, x)  # type: ignore[call-overload]


@graph
def map_missing_collection(values: DataList) -> DataList:
    """Map with only the callable; rejected as missing the collection."""
    return parallel_map(increment)  # type: ignore[call-overload]
