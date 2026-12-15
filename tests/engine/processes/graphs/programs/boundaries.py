###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Task and graph boundaries of block-compiled graphs: process classes and module-qualified callees."""

import typing as t
from functools import partial

import pydantic

from aiida.calculations.arithmetic.add import ArithmeticAddCalculation
from aiida.engine import WorkChain, calcfunction, graph, task
from aiida.engine.processes.exit_code import ExitCode, ExitCodeEnum
from aiida.engine.processes.graphs.results import Err, Ok, Result
from aiida.engine.processes.port_model import PortModel
from aiida.orm import Code, Int
from tests.engine.processes.graphs.programs import python_blocks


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

    def add_numbers(self) -> None:
        """Store the sum of the two inputs."""
        self.out('result', add(self.inputs.x, self.inputs.y))


add_chain = task(AddWorkChain)
add_calc = task(ArithmeticAddCalculation)


class ArithmeticPair(PortModel):
    """Named outputs of the arithmetic pair task."""

    sum: int
    product: int


@task
def arithmetic_pair(x: int, y: int) -> ArithmeticPair:
    """Return the sum and product as named outputs."""
    return ArithmeticPair(sum=x + y, product=x * y)


@task
def add_natives(x: int, y: int) -> int:
    """Add two integers; natives in, native out."""
    return x + y


class ScaleConfig(pydantic.BaseModel):
    """A flat structured task input with a default."""

    scale: int = 2


@task
def box(value: int) -> Int:
    """Box a native integer as a node."""
    return Int(value)


@task
def sum_pair(pair: ArithmeticPair) -> int:
    """Consume a whole structured input."""
    return pair.sum + pair.product


@task
def scale_value(value: int, config: ScaleConfig) -> int:
    """Scale a value through a pydantic task input."""
    return value * config.scale


class DivisionErrors(ExitCodeEnum):
    """Declared failures of the signed division task."""

    ZERO_DENOMINATOR = ExitCode(410, 'The denominator is zero.')
    NEGATIVE_RESULT = ExitCode(411, 'The result is negative.')


@task
def divide_signed(numerator: float, denominator: float) -> Result[float, DivisionErrors]:
    """Divide, routing declared failures to the error arm."""
    if denominator == 0:
        return Err(DivisionErrors.ZERO_DENOMINATOR)
    result = numerator / denominator
    if result < 0:
        return Err(DivisionErrors.NEGATIVE_RESULT)
    return Ok(result)


@task
def recover_zero(error: DivisionErrors) -> float:
    """Recover a zero denominator with a zero result."""
    return 0.0


@task
def union_fallback(numerator: float, error: DivisionErrors) -> float:
    """Recover any other failure by negating the numerator."""
    return -numerator


class InnerSettings(PortModel):
    """A nested structured value, stored two levels deep."""

    count: int
    nullable: int | None = None


class OuterSettings(PortModel):
    """A structured value nesting another model."""

    settings: InnerSettings


@task
def read_nested(config: OuterSettings) -> int:
    """Read a nested namespace selected two levels deep."""
    return config.settings.count + (config.settings.nullable or 0)


@graph
def unpack_pair(x: int, y: int) -> int:
    # Unpacking a model-typed handle reads field names to mypy; the compiler binds declared outputs.
    summation, _ = arithmetic_pair(x=x, y=y)
    return summation  # type: ignore[return-value]


@graph
def unpack_pair_named(x: int, y: int) -> int:
    _summation, product = arithmetic_pair(x=x, y=y)
    return product  # type: ignore[return-value]


@graph
def select_pair(x: int, y: int) -> int:
    pair = arithmetic_pair(x=x, y=y)
    doubled: int = pair['sum'] + pair.sum
    result = add_natives(x=doubled, y=doubled)
    return result


@graph
def calcjob_output(x: int, y: int) -> int | float:
    total = add_calc(x=x, y=y)
    return total.sum


@graph
def data_live_value(value: int, code: Code) -> int | float:
    """Hold a Data node and a Code input across blocks to a later CalcJob boundary."""
    boxed: t.Any = box(value=value)
    doubled: int = boxed * 2
    total = add_calc(x=doubled, y=value, code=code)
    return total.sum


@graph
def forward_namespace(x: int, y: int) -> int:
    pair = arithmetic_pair(x=x, y=y)
    result = sum_pair(pair=pair)
    return result


@graph
def scaled_graph(value: int, config: ScaleConfig) -> int:
    result = scale_value(value=value, config=config)
    return result


@graph
def structured_return(x: int, y: int) -> dict[str, int]:
    total, product = arithmetic_pair(x=x, y=y)
    return {'total': total, 'product': product}  # type: ignore[dict-item]


@graph
def namespace_return(x: int, y: int) -> ArithmeticPair:
    pair = arithmetic_pair(x=x, y=y)
    return pair


@graph
def direct_call_return(value: int) -> int:
    return add_natives(x=value, y=1)


@graph
def named_calls(value: int) -> int:
    prepare = python_blocks.increment.bind('prepare_sum')
    finish = add_natives.bind('finish_sum')
    first = prepare(value)
    result = finish(first, 1)
    return result


@graph
def reconfigured_callers(value: int) -> int:
    original = add_natives.bind('first')
    second = original.bind('second')(x=value, y=2)
    result = original(x=second, y=1)
    return result


@graph
def caller_in_branches(value: int, flag: bool) -> int:
    condition = add_natives.bind('adjust')
    if flag:
        result = condition(x=value, y=1)
    else:
        result = condition(x=value, y=-1)
    return result


@graph
def argument_free_bind(x: int, y: int) -> int:
    configured = add_natives.bind()
    return configured(x=x, y=y)


@graph
def reused_partial(x: int) -> int:
    configured: t.Any = partial(add_natives, y=1 + x)
    first = configured(x)
    result = configured(first)
    return result


@graph
def partial_subgraph(x: int, z: int) -> int:
    configured: t.Any = partial(partial(child_default.bind('calibrated'), value=x), amount=z)
    result = configured()
    return result


@graph
def partial_namespace(count: int) -> int:
    configured: t.Any = partial(
        read_nested,
        config={'settings': {'count': count}},  # type: ignore[arg-type]
    )
    result = configured(config={'settings': {'nullable': None}})
    return result


@graph
def ratio_signed(numerator: float, denominator: float) -> float:
    value, error = divide_signed.bind(catch=True)(numerator=numerator, denominator=denominator)
    if error is None:
        selected = value
    elif error is DivisionErrors.ZERO_DENOMINATOR:
        selected = recover_zero(error=error)
    else:
        selected = union_fallback(numerator=numerator, error=error)
    return selected


@graph
def selected_ratio(numerator: float, denominator: float) -> float:
    outcome = divide_signed.bind('fallible', catch=True)(numerator=numerator, denominator=denominator)
    if outcome.error is None:
        selected = outcome.value
    else:
        selected = union_fallback(numerator=numerator, error=outcome.error)
    return selected


@graph
def aliased_catch(numerator: float, denominator: float) -> float:
    value, _ = divide_signed.bind('quotient', True)(numerator=numerator, denominator=denominator)
    return value


@graph
def override_catch(numerator: float, denominator: float) -> float:
    configured = divide_signed.bind(catch=True)
    value = configured.bind(catch=False)(numerator=numerator, denominator=denominator)
    return value


@graph
def invalid_graph_catch(value: int) -> int:
    result = child_default.bind(catch=True)(value=value)
    return result


@graph
def catch_without_declared_failures(value: int) -> int:
    result = add_natives.bind(catch=True)(x=value, y=1)
    return result


@graph
def duplicate_call_alias(value: int) -> int:
    first = add_natives.bind(alias='same')(x=value, y=1)
    second = add_natives.bind(alias='same')(x=first, y=2)
    return second


@graph
def invalid_call_alias(value: int) -> int:
    result = add_natives.bind(alias='not-a-label')(x=value, y=1)
    return result


@graph
def dynamic_call_alias(value: int, name: str) -> int:
    result = add_natives.bind(alias=name)(x=value, y=1)
    return result


@graph
def unknown_call_option(value: int) -> int:
    result = add_natives.bind(name='named')(x=value, y=1)  # type: ignore[call-arg]
    return result


@graph
def unpacked_call_options(value: int) -> int:
    options: t.Any = {'alias': 'named'}
    result = add_natives.bind(**options)(x=value, y=1)
    return result


@graph
def starred_call_options(value: int) -> int:
    result = add_natives.bind(*('named',))(x=value, y=1)
    return result


@graph
def duplicate_call_option(value: int) -> int:
    result = add_natives.bind('first', alias='second')(x=value, y=1)  # type: ignore[misc]
    return result


@graph
def caller_as_output(value: int) -> int:
    configured = add_natives.bind(alias='named')
    return configured  # type: ignore[return-value]


@graph
def catch_after_invocation(value: int) -> int:
    bound = add_natives(x=value, y=1).bind(catch=True)  # type: ignore[attr-defined]
    result = bound(x=value, y=1)
    return result


@graph
def caller_reassignment(value: int) -> int:
    configured = add_natives.bind(catch=False)
    configured = add_natives.bind(catch=True)
    return configured(x=value, y=1)


@graph
def partial_duplicate_at_invocation(x: int) -> int:
    result = partial(add_natives, x=1)(x=x, y=2)
    return result


@graph
def partial_duplicate_at_configuration(x: int) -> int:
    result = partial(partial(add_natives, x=1), x=x)(y=2)
    return result


@graph
def partial_unknown_input(x: int) -> int:
    result = partial(add_natives, z=1)(x=x, y=2)  # type: ignore[call-arg]
    return result


@graph
def partial_positional_input(x: int) -> int:
    result = partial(add_natives, 2)(x)
    return result


@graph
def mixed_dict_return(value: int) -> dict[str, int]:
    prepared: int = value + 1
    total = add_natives(x=prepared, y=value)
    return {'total': total, 'prepared': prepared}


@graph
def duplicate_dict_key(value: int) -> dict[str, int]:
    first = add_natives(x=value, y=value)
    return {'total': first, 'total': first}  # noqa: F601 - rejected shape


@graph
def unquoted_dict_key(value: int) -> dict[str, int]:
    first = add_natives(x=value, y=value)
    return {'not a name': first}


@graph
def scaled_default(value: int, amount: int = 3, *, scale: int = 2) -> int:
    first = add_natives(x=value, y=amount)
    result = add_natives(x=first, y=scale)
    return result


@graph
def child_positional(first: int, second: int, /) -> int:
    result = add_natives(x=first, y=second)
    return result


@graph
def parent_positional(value: int) -> int:
    result = child_positional(value, 1)
    return result


@graph
def child_default(value: int, amount: int = 3) -> int:
    result = add_natives(x=value, y=amount)
    return result


@graph
def parent_default(value: int) -> int:
    result = child_default(value=value)
    return result


@graph
def variadic_graph(value: int, *rest: int) -> int:
    result = add_natives(x=value, y=value)
    return result


@graph
def kwargs_graph(value: int, **options: int) -> int:
    result = add_natives(x=value, y=value)
    return result


@graph
def bad_default(value: t.Any = object()) -> int:
    result = add_natives(x=value, y=value)
    return result


@graph
def native_field_read(value: int) -> int:
    boxed: t.Any = box(value=value)
    result = add_natives(x=boxed.value, y=value)
    return result


@graph
def native_item_read(value: int) -> int:
    boxed: t.Any = box(value=value)
    result = add_natives(x=boxed[0], y=value)
    return result


@graph
def unpack_arity_mismatch(value: int) -> int:
    _first, _second, _third = arithmetic_pair(x=value, y=value)
    return value


@graph
def unpack_scalar(value: int) -> int:
    first, _second = add_chain(x=value, y=value)
    return first


@graph
def unknown_output_field(value: int) -> int:
    pair: t.Any = arithmetic_pair(x=value, y=value)
    result = add_natives(x=pair.difference, y=value)
    return result


@graph
def whole_namespace_read(value: int) -> int:
    pair = arithmetic_pair(x=value, y=value)
    prepared: int = len(str(pair))
    result = add_natives(x=prepared, y=value)
    return result


@graph
def workchain_sum(x: int, y: int) -> int:
    offset: int = y * 2
    total = add_chain(x=x, y=offset)
    return total


@graph
def calcjob_recognized(x: int, y: int) -> int:
    """Compile a `CalcJob` call to a task call; its code arrives through `runtime_config`."""
    added = add_calc(x=x, y=y)  # noqa: F841 - compiled for its step only
    total = add_chain(x=x, y=y)
    return total


@graph
def module_qualified(value: int) -> int:
    result = python_blocks.increment(value=value)
    return result


@graph
def nested_qualified(value: int) -> int:
    result = python_blocks.increment(value=python_blocks.increment(value=value))
    return result


@graph
def aliased_handle(value: int) -> int:
    alias = python_blocks.increment  # noqa: F841 - rejected reference
    result = add_chain(x=value, y=value)
    return result


@graph
def handle_method(value: int) -> int:
    prepared: int = python_blocks.increment.run(value=value)
    result = add_chain(x=prepared, y=value)
    return result


@graph
def positional_process(value: int) -> int:
    result = add_chain(value, value)
    return result


@graph
def unknown_process_input(value: int) -> int:
    result = add_chain(x=value, z=value)
    return result


@graph
def missing_process_input(value: int) -> int:
    result = add_chain(x=value)
    return result


@graph
def calcjob_in_condition(value: int) -> int:
    result = add_chain(x=value, y=value)
    if add_calc(x=value, y=value):
        result = add_chain(x=value, y=value)
    return result
