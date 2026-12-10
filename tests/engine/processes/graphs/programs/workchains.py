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

from aiida.engine import Failure, Forward, WorkChain, calcfunction, task
from aiida.engine.processes.graphs.lowering import graph
from aiida.orm import Bool, Dict, Float, Int
from tests.engine.processes.graphs.programs.tasks import combine_model, decrement, is_positive


@calcfunction
def add(x: Int, y: Int) -> Int:
    """Add two integers; creating nodes belongs in a `calcfunction`, not the `WorkChain` body."""
    return Int(x.value + y.value)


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
    return total.result


@graph
def add_twice(x: Int, y: Int) -> int:
    """Add two numbers through two chained `WorkChain` calls."""
    first = add_chain(x=x, y=y)
    second = add_chain(x=first.result, y=y)
    return second.result


@graph
def forward_declared(x: Int, y: Int) -> int:
    """Wire a dynamic namespace whole; only its declared outputs reach the static input."""
    pair = bonus_pair_chain(x=x, y=y)
    return combine_model(pair=pair)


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
def pack_text(text: Dict):
    """Expose a single field as a namespace rather than as a leaf result."""
    return {'bundle': {'text': text}}


@graph
def loop_into_dynamic_input(text: Dict, rounds: int) -> Dict:
    """Wire a namespace carried by a loop to a dynamic process input."""
    items = pack_text(text=text)
    while is_positive(value=rounds):
        items = pack_text(text=text)
        rounds = decrement(value=rounds)
    return consume_dynamic_input(items=items)


@calcfunction
def make_result() -> Float:
    """Store the successful result."""
    return Float(1.0)


class FlakyChain(WorkChain):
    """Fail with a mapped status or store one result, leaving the other arm absent."""

    @classmethod
    def define(cls, spec) -> None:  # type: ignore[override]
        super().define(spec)
        spec.input('fail', valid_type=Bool)
        spec.outputs.dynamic = True
        spec.exit_code(410, 'ERROR_UNSTABLE', message='Unstable chain.')
        spec.outline(cls.produce)

    def produce(self):
        """Exit mapped without outputs, or store the result."""
        if self.inputs.fail.value:
            return self.exit_codes.ERROR_UNSTABLE
        self.out('result', make_result())


flaky_chain = task(FlakyChain, outputs={'result': Float})
flaky_chain_from_spec = task(FlakyChain, outputs={'result': Float})


@task
def recover_chain() -> str:
    """Recover from the declared chain failure."""
    return 'recovered from Unstable chain.'


@task
def read_result(result: float) -> str:
    """Read the successful result."""
    return f'result:{result}'


@task
def ensure_result(value: float | None) -> str:
    """Handle a success value or its absence."""
    if value is None:
        return 'recovered from Unstable chain.'
    return f'result:{value}'


@graph
def recover_unproduced(fail: bool) -> str:
    """Recover using the caught failure metadata when the chain produces no outputs."""
    caller = flaky_chain.bind(catch=True)
    value, failure = caller.bind('flaky_chain')(fail=fail)
    if isinstance(failure, Failure):
        selected = recover_chain()
    else:
        selected = read_result(result=value)
    return selected


@graph
def recover_using_spec(fail: bool) -> str:
    """Catch a WorkChain failure by its spec label without an explicit mapping."""
    value, failure = flaky_chain_from_spec.bind(catch=True)(fail=fail)
    if isinstance(failure, FlakyChain.ExitCodes.ERROR_UNSTABLE):
        selected = read_result(result=0.0)
    else:
        selected = read_result(result=value)
    return selected


@graph
def uncaught_using_spec(fail: bool) -> float:
    return flaky_chain_from_spec(fail=fail).result


@graph
def read_absent_arm(fail: bool) -> str:
    """Read the success value even when it is absent."""
    value, _ = flaky_chain.bind(catch=True)(fail=fail)
    return ensure_result(value=value)


class FlakyStaticChain(WorkChain):
    """Fail with a mapped status or store one static result, leaving the other arm absent."""

    @classmethod
    def define(cls, spec) -> None:  # type: ignore[override]
        super().define(spec)
        spec.input('fail', valid_type=Bool)
        spec.output('result', valid_type=Float)
        spec.exit_code(410, 'ERROR_UNSTABLE', message='Unstable chain.')
        spec.outline(cls.produce)

    def produce(self):
        """Exit mapped without outputs, or store the static result."""
        if self.inputs.fail.value:
            return self.exit_codes.ERROR_UNSTABLE
        self.out('result', make_result())


flaky_static_chain = task(FlakyStaticChain)


@graph
def recover_static(fail: bool) -> str:
    """Recover from a mapped failure that leaves a static output absent."""
    value, failure = flaky_static_chain.bind(catch=True)(fail=fail)
    if isinstance(failure, Failure):
        selected = recover_chain()
    else:
        selected = read_result(result=value)
    return selected


@graph
def read_absent_static(fail: bool) -> str:
    """Read a static success arm unconditionally; absence arrives as `None`."""
    value, _ = flaky_static_chain.bind(catch=True)(fail=fail)
    return ensure_result(value=value)
