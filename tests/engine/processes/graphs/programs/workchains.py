###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""`WorkChain` tasks shared by the graph behavior suites."""

import typing as t

from aiida.engine import Forward, WorkChain, calcfunction, dataflow, graph, task
from aiida.engine.processes.exit_code import ExitCode, ExitCodeEnum
from aiida.orm import Bool, Dict, Float, Int
from tests.engine.processes.graphs.programs import tasks
from tests.engine.processes.graphs.programs.tasks import combine_model, decrement, is_positive


@calcfunction
def add(x: Int, y: Int) -> Int:
    """Add two integers; creating nodes belongs in a `calcfunction`, not the `WorkChain` body."""
    result = Int(x.value + y.value)
    return result


class AddWorkChain(WorkChain):
    """Add two integers through a single outline step."""

    @classmethod
    def define(cls, spec) -> None:  # type: ignore[override]
        super().define(spec)
        spec.input('x', valid_type=Int)
        spec.input('y', valid_type=Int)
        spec.output('result', valid_type=Int)
        spec.outline(cls.add_numbers)

    def add_numbers(self):
        """Store the sum of the two inputs."""
        self.out('result', add(self.inputs.x, self.inputs.y))


add_chain = task(AddWorkChain)


class OptionalInputWorkChain(WorkChain):
    """Return `x`; `y` is optional and has no default."""

    @classmethod
    def define(cls, spec) -> None:  # type: ignore[override]
        super().define(spec)
        spec.input('x', valid_type=Int)
        spec.input('y', valid_type=Int, required=False)
        spec.output('result', valid_type=Int)
        spec.outline(cls.return_x)

    def return_x(self):
        """Return the required input unchanged."""
        self.out('result', self.inputs.x)


optional_input_chain = task(OptionalInputWorkChain)


@graph
def forward_optional_field(bundle: t.Annotated[t.Any, Forward(optional_input_chain)]) -> int | None:
    """Return an optional forwarded field without a default; an omitted one emits no output."""
    return bundle.y


@calcfunction
def pair_with_bonus(x: Int, y: Int) -> dict[str, Int]:
    """Return the sum and product, plus an extra `bonus` node."""
    return {'sum': Int(x.value + y.value), 'product': Int(x.value * y.value), 'bonus': Int(0)}


class BonusPairWorkChain(WorkChain):
    """Emit the pair outputs and an undeclared `bonus` on dynamic outputs."""

    @classmethod
    def define(cls, spec) -> None:  # type: ignore[override]
        super().define(spec)
        spec.input('x', valid_type=Int)
        spec.input('y', valid_type=Int)
        spec.outputs.dynamic = True
        spec.outline(cls.emit)

    def emit(self):
        """Return every node of the calculation, declared or not."""
        for label, node in pair_with_bonus(self.inputs.x, self.inputs.y).items():
            self.out(label, node)


bonus_pair_chain = task(BonusPairWorkChain, outputs={'sum': Int, 'product': Int})


@graph
def select_declared(x: Int, y: Int, flag: bool) -> int:
    """Route a dynamic namespace into a branch; only its declared outputs enter the region."""
    pair = bonus_pair_chain(x=x, y=y)
    if flag:
        selected = pair.sum
    else:
        selected = pair.product
    return selected


@graph
def add_single(x: Int, y: Int) -> int:
    """Add two numbers through a single `WorkChain` call."""
    total = add_chain(x=x, y=y)
    return total


@graph
def add_independent(x: Int, y: Int) -> int:
    """Add two numbers through two independent `WorkChain` calls in a dataflow block."""
    with dataflow():
        first = add_chain(x=x, y=y)
        second = add_chain(x=y, y=x)
    result = tasks.add(x=first, y=second)
    return result


@graph
def add_twice(x: Int, y: Int) -> int:
    """Add two numbers through two chained `WorkChain` calls."""
    first = add_chain(x=x, y=y)
    second = add_chain(x=first, y=y)
    return second


@graph
def forward_declared(x: Int, y: Int) -> int:
    """Wire a dynamic namespace whole; only its declared outputs reach the static input."""
    pair = bonus_pair_chain(x=x, y=y)
    result = combine_model(pair=pair)
    return result


@graph
def forward_optional_namespace(bundle: t.Annotated[t.Any, Forward(optional_input_chain)]):
    """Return a forwarded namespace; an omitted optional field stays out of it."""
    return bundle


class DynamicInputWorkChain(WorkChain):
    """Return a node from an optional dynamic input namespace."""

    @classmethod
    def define(cls, spec) -> None:  # type: ignore[override]
        super().define(spec)
        spec.input_namespace('items', required=False, dynamic=True, valid_type=Dict)
        spec.output('result', valid_type=Dict)
        spec.outline(cls.forward_text)

    def forward_text(self) -> None:
        """Forward an undeclared field from the dynamic namespace."""
        self.out('result', self.inputs['items']['text'])


consume_dynamic_input = task(DynamicInputWorkChain)


@graph
def pack_text(text: Dict) -> dict[str, dict[str, Dict]]:
    """Expose a single field as a namespace rather than as a leaf result."""
    return {'bundle': {'text': text}}


@graph
def loop_into_dynamic_input(text: Dict, rounds: int) -> Dict:
    """Wire a namespace carried by a loop to a dynamic process input."""
    items = pack_text(text=text)
    running = is_positive(value=rounds)
    while running:
        items = pack_text(text=text)
        rounds = decrement(value=rounds)
        running = is_positive(value=rounds)
    result = consume_dynamic_input(items=items)
    return result


class ChainErrors(ExitCodeEnum):
    """Declared failures of the `flaky_chain` task."""

    UNSTABLE = ExitCode(410, 'Unstable chain.')


@calcfunction
def make_result() -> Float:
    """Store the successful result."""
    result = Float(1.0)
    return result


class FlakyChain(WorkChain):
    """Fail with a mapped status or store one result, leaving the other arm absent."""

    @classmethod
    def define(cls, spec) -> None:  # type: ignore[override]
        super().define(spec)
        spec.input('fail', valid_type=Bool)
        spec.outputs.dynamic = True
        spec.outline(cls.produce)

    def produce(self):
        """Exit mapped without outputs, or store the result."""
        if self.inputs.fail.value:
            return ChainErrors.UNSTABLE.value
        self.out('result', make_result())


flaky_chain = task(FlakyChain, outputs={'result': Float}, errors=ChainErrors)


@task
def recover_chain(error: ChainErrors) -> str:
    """Recover from the declared chain failure."""
    return f'recovered from {error.value.status}'


@task
def read_result(result: float) -> str:
    """Read the successful result."""
    return f'result:{result}'


@task
def ensure_result(value: float | None, error: ChainErrors | None) -> str:
    """Read both arms; the absent success arm arrives as `None`."""
    if error is not None:
        return f'recovered from {error.value.status}'
    assert value is not None
    return f'result:{value}'


@graph
def recover_unproduced(fail: bool) -> str:
    """Run a chain that may fail mapped without outputs, recovering on its error arm."""
    caller = flaky_chain.bind(catch=True)
    ran = caller.bind('flaky_chain')(fail=fail)
    if ran.error is not None:
        selected = recover_chain(error=ran.error)
    else:
        selected = read_result(result=ran.value)
    return selected


@graph
def read_absent_arm(fail: bool) -> str:
    """Read both arms unconditionally; the absent success arm arrives as `None`."""
    ran = flaky_chain.bind(catch=True)(fail=fail)
    result = ensure_result(value=ran.value, error=ran.error)
    return result


class FlakyStaticChain(WorkChain):
    """Fail with a mapped status or store one static result, leaving the other arm absent."""

    @classmethod
    def define(cls, spec) -> None:  # type: ignore[override]
        super().define(spec)
        spec.input('fail', valid_type=Bool)
        spec.output('result', valid_type=Float)
        spec.outline(cls.produce)

    def produce(self):
        """Exit mapped without outputs, or store the static result."""
        if self.inputs.fail.value:
            return ChainErrors.UNSTABLE.value
        self.out('result', make_result())


flaky_static_chain = task(FlakyStaticChain, errors=ChainErrors)


class ErrorOutputChain(WorkChain):
    """Declare an `error` output of its own, the name a declared failure arm takes."""

    @classmethod
    def define(cls, spec) -> None:  # type: ignore[override]
        super().define(spec)
        spec.output('error', valid_type=Int, required=False)
        spec.outline(cls.finish)

    def finish(self) -> None:
        """Finish without outputs."""


@graph
def recover_static(fail: bool) -> str:
    """Recover from a mapped failure that leaves a static output absent."""
    ran = flaky_static_chain.bind(catch=True)(fail=fail)
    if ran.error is not None:
        selected = recover_chain(error=ran.error)
    else:
        selected = read_result(result=ran.value)
    return selected


@graph
def read_absent_static(fail: bool) -> str:
    """Read a static success arm unconditionally; absence arrives as `None`."""
    ran = flaky_static_chain.bind(catch=True)(fail=fail)
    result = ensure_result(value=ran.value, error=ran.error)
    return result


@graph
def independent_workchain_and_function_chain(value: int) -> int:
    with dataflow():
        _pending = add_chain(x=value, y=value)
        first = decrement(value=value)
        result = decrement(value=first)
    return result
