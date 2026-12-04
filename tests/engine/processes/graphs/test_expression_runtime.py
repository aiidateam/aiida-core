###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Runtime contracts for graph expression steps."""

import io
import json

import pytest

from aiida import orm
from aiida.common.exceptions import GraphLanguageError, GraphRuntimeError, GraphTypeCheckError
from aiida.engine import _checkpoint_pickle
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.expressions import (
    BinaryOperation,
    BinaryOperator,
    Literal,
    MemberCall,
    MemberReceiverType,
    Reference,
    load_expression,
)
from aiida.engine.processes.graphs.ir import (
    Dependency,
    Endpoint,
    ExprStep,
    GraphIR,
    OrderDependency,
    ProcessTask,
    Source,
    StepId,
)
from aiida.engine.processes.graphs.lowering import GraphHandle
from aiida.engine.processes.graphs.port_declarations import (
    LeafPortDeclaration,
    LeafType,
    NamespaceType,
    PortNamespaceDeclaration,
    value_type_of,
)
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.engine.processes.graphs.python_operations import execute_operation
from aiida.engine.processes.graphs.run import GraphRun
from aiida.engine.processes.persistence import CheckpointPayload
from tests.engine.processes.graphs.programs import expressions, tasks
from tests.engine.processes.graphs.programs.mutability import expand

pytestmark = pytest.mark.presto

_PRODUCER_ID = StepId(0)
_CONSUMER_ID = StepId(1)


def test_sum_matches_python() -> None:
    values = [1e16, 1.0, -1e16]
    assert execute_operation('sum', (values,)) == sum(values)


def test_nested_call_becomes_an_expression_dependency() -> None:
    """Lower the nested task once and capture its output in the arithmetic step."""
    template = expressions.mixed_expression.build()
    producer, evaluation, *_ = template.steps
    assert isinstance(producer, ProcessTask)
    assert producer.inputs == {'y': 2}
    assert isinstance(evaluation, ExprStep)
    assert evaluation.expression == BinaryOperation(
        operation=BinaryOperator.ADD,
        left=Literal(value=1),
        right=BinaryOperation(
            operation=BinaryOperator.MULTIPLY,
            left=Literal(value=3),
            right=Reference(path='operand_0'),
        ),
    )
    assert Dependency(Source.GRAPH_INPUT, producer.id, 'value', 'x') in template.dependencies
    assert Dependency(producer.id, evaluation.id, 'result', 'operand_0') in template.dependencies


def test_expression_captures_a_repeated_input_once() -> None:
    """Repeated reads share a dependency even when a task appears between them."""
    template = expressions.repeated_expression_input.build()
    producer, evaluation, _ = template.steps
    assert isinstance(producer, ProcessTask)
    assert isinstance(evaluation, ExprStep)
    assert [dependency for dependency in template.dependencies if dependency.target == evaluation.id] == [
        Dependency(Source.GRAPH_INPUT, evaluation.id, 'value', 'operand_0'),
        Dependency(producer.id, evaluation.id, 'result', 'operand_1'),
    ]
    assert isinstance(evaluation.expression, BinaryOperation)
    assert evaluation.expression.left == Reference(path='operand_0')
    assert isinstance(evaluation.expression.right, BinaryOperation)
    assert evaluation.expression.right.right == Reference(path='operand_0')


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'expected', 'processes', 'evaluations'),
    [
        (expressions.arithmetic_expression, 7, 1, 1),
        (expressions.mixed_expression, 20, 3, 2),
        (expressions.generic_expression, 9, 2, 1),
    ],
)
def test_lower_and_evaluate_nested_expressions(
    declaration: GraphHandle[..., int], expected: int, processes: int, evaluations: int
) -> None:
    """Materialize process calls once and keep nested Python operations in the same tree."""
    template = declaration.build()
    evaluation = [step for step in template.steps if isinstance(step, ExprStep)]
    assert len(evaluation) == evaluations
    assert all(isinstance(step.expression, BinaryOperation) for step in evaluation)
    if declaration is expressions.mixed_expression:
        assert isinstance(evaluation[0].expression.right, BinaryOperation)
    assert GraphIR.from_dict(json.loads(json.dumps(template.to_dict()))) == template
    given = {} if declaration is expressions.arithmetic_expression else {'value': 4}
    outputs, node = run_get_node(declaration, **given)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == processes


@pytest.mark.usefixtures('aiida_profile_clean')
def test_lower_and_evaluate_builtin_members() -> None:
    """A method chain needs no additional task even when its receiver depends on a task."""
    template = expressions.member_expression.build()
    evaluation = [step for step in template.steps if isinstance(step, ExprStep)]
    assert len(evaluation) == 2
    outer = evaluation[0].expression
    assert isinstance(outer, MemberCall)
    assert outer.receiver_type is MemberReceiverType.INT
    assert outer.member == 'bit_length'
    assert isinstance(outer.receiver, MemberCall)
    assert outer.receiver.member == 'bit_count'
    assert isinstance(outer.receiver.receiver, BinaryOperation)
    assert outer.receiver.receiver.left == Reference(path='operand_0')
    producer = template.steps[0]
    assert isinstance(producer, ProcessTask)
    assert Dependency(producer.id, evaluation[0].id, 'result', 'operand_0') in template.dependencies
    assert GraphIR.from_dict(json.loads(json.dumps(template.to_dict()))) == template

    outputs, node = run_get_node(expressions.member_expression, value=5)
    assert node.is_finished_ok
    assert outputs['result'].value == 4
    assert len(node.called) == 2


@pytest.mark.parametrize('value', [258, -2])
def test_member_argument_binding(value: int) -> None:
    """Positional and keyword syntax bind to the same parameter mapping used by the runner."""
    template = expressions.encode_integer.build()
    evaluation = template.steps[0]
    assert isinstance(evaluation, ExprStep)
    assert isinstance(evaluation.expression, MemberCall)
    assert evaluation.expression.arguments == {
        'length': Literal(value=2),
        'byteorder': Literal(value='little'),
        'signed': Literal(value=True),
    }
    state = GraphRun(GraphIR.from_dict(template.to_dict()), given={'value': value})
    assert not state.step().starts
    assert state.passed[evaluation.id]['result'] == value.to_bytes(2, 'little', signed=True)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'expected'), [(expressions.integer_properties, 12), (expressions.integer_from_bytes, 7)]
)
def test_lower_and_evaluate_extended_integer_members(declaration: GraphHandle, expected: int) -> None:
    """Round-trip property reads and class calls, then wire their values into a task."""
    template = declaration.build()
    assert GraphIR.from_dict(json.loads(json.dumps(template.to_dict()))) == template
    outputs, node = run_get_node(declaration, value=orm.Int(5))
    assert node.is_finished_ok
    assert outputs['result'].value == expected


def test_integer_ratio_retains_tuple_in_checkpoint() -> None:
    """A tuple can live in the runner without becoming a stored node."""
    template = GraphIR.from_dict(expressions.integer_ratio.build().to_dict())
    state = GraphRun(template, given={'value': -5})
    assert not state.step().starts
    payload = CheckpointPayload({'run': state.to_dict()})
    saved = _checkpoint_pickle.loads_unsafe(_checkpoint_pickle.dumps(payload))['run']
    restored = GraphRun.from_dict(template, state.given, saved)
    assert restored.passed == {template.step('expression').id: {'result': (-5, 1)}}


def test_is_integer_follows_python_version() -> None:
    """Reject is_integer before Python 3.12 instead of inventing an older signature."""
    if not hasattr(int, 'is_integer'):
        with pytest.raises(GraphLanguageError, match=r'int\.is_integer.*requires Python 3\.12'):
            expressions.integer_is_integer.build()
        return
    template = GraphIR.from_dict(expressions.integer_is_integer.build().to_dict())
    state = GraphRun(template, given={'value': 5})
    assert not state.step().starts
    assert state.passed[template.step('expression').id]['result'] is True


def test_member_reports_value_dependent_failure() -> None:
    """A value too large for the requested byte length fails in the evaluator."""
    template = expressions.encode_integer.build()
    with pytest.raises(GraphRuntimeError, match=r'member `int.to_bytes` failed'):
        GraphRun(template, given={'value': 65536}).step()


@pytest.mark.parametrize(
    ('declaration', 'message'),
    [
        (expressions.unsupported_member, '__int__.*is not supported'),
        (expressions.invalid_member_arguments, 'invalid arguments for member'),
        (expressions.invalid_member_argument_type, r'`int.to_bytes` argument `length` requires non-nullable `int`'),
        (expressions.invalid_property_receiver, 'integer properties in graph expressions require an int receiver'),
        (expressions.invalid_class_member, 'requires an integer instance'),
        (
            expressions.invalid_from_bytes_argument,
            r'`int.from_bytes` argument `bytes` requires `bytes` or `list\[int\]` or `range`',
        ),
    ],
)
def test_invalid_member_calls_fail_during_build(declaration: GraphHandle, message: str) -> None:
    """The compiler only accepts registered members with valid argument bindings."""
    with pytest.raises(GraphLanguageError, match=message):
        declaration.build()


def test_member_load_rejects_unregistered_name() -> None:
    """Stored expressions cannot call methods outside the registry."""
    template = expressions.encode_integer.build().to_dict()
    template['tasks'][0]['expression']['member'] = '__getattribute__'
    with pytest.raises(GraphTypeCheckError, match='is not supported'):
        GraphIR.from_dict(template)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'argument', 'expected'),
    [
        pytest.param(expressions.structure_cell_component, 'structure', 2.5, id='nested-collection'),
        pytest.param(expressions.singlefile_name, 'file', 'input:example.txt', id='inherited-property'),
    ],
)
def test_data_property_round_trip(declaration: GraphHandle, argument: str, expected: float | str) -> None:
    """A worker reads typed properties directly from the supplied ORM node."""
    if argument == 'structure':
        value = orm.StructureData(cell=[[2.5, 0, 0], [0, 1, 0], [0, 0, 1]])
    else:
        value = orm.SinglefileData(file=io.BytesIO(b'example'), filename='example.txt')
        value.label = 'input'
    template = declaration.build()
    rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
    assert rebuilt == template
    outputs, node = run_get_node(GraphProcess, **GraphProcess._launch_inputs(rebuilt, {argument: value}))
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


@pytest.mark.parametrize(
    ('declaration', 'message'),
    [
        pytest.param(expressions.untyped_data_property, 'requires a return annotation', id='untyped'),
        pytest.param(expressions.data_method_as_attribute, 'not a public property', id='method'),
        pytest.param(expressions.nullable_data_property, 'non-nullable ORM Data receiver', id='nullable'),
    ],
)
def test_invalid_data_property_reads(declaration: GraphHandle, message: str) -> None:
    with pytest.raises(GraphLanguageError, match=message):
        declaration.build()


def test_data_property_load_checks_public_contract() -> None:
    template = expressions.structure_cell_component.build().to_dict()
    projection = next(task['expression'] for task in template['tasks'] if task['kind'] == 'expression')
    assert projection['kind'] == 'application'
    attribute = projection['operands'][0]['operands'][0]
    assert attribute['kind'] == 'attribute'
    attribute['attribute'] = '__class__'
    with pytest.raises(GraphTypeCheckError, match='not a public property'):
        GraphIR.from_dict(template)


def test_property_load_rejects_unregistered_name() -> None:
    """Stored property reads cannot access attributes outside the allowlist."""
    with pytest.raises(GraphTypeCheckError, match='unsupported integer property'):
        load_expression({'kind': 'int_property', 'member': '__class__', 'receiver': {'kind': 'literal', 'value': 1}})


def test_expression_has_no_result_attribute() -> None:
    with pytest.raises(GraphLanguageError, match='has no fields to select'):
        expressions.expression_result_attribute.build()


def test_member_load_rejects_mistyped_argument() -> None:
    """Stored expressions must also satisfy the registered argument types."""
    template = expressions.encode_integer.build().to_dict()
    arguments = template['tasks'][0]['expression']['arguments']
    signed = next(item for item in arguments if item[0] == 'signed')
    signed[1] = {'kind': 'literal', 'value': 1}
    with pytest.raises(GraphTypeCheckError, match=r'argument `signed` requires non-nullable `bool`'):
        GraphIR.from_dict(template)


def test_evaluation_checks_finite_results() -> None:
    """A finite input can still overflow during expression evaluation."""
    step = ExprStep(
        id=_PRODUCER_ID,
        name='product',
        expression=BinaryOperation(
            operation=BinaryOperator.MULTIPLY, left=Literal(value=1e300), right=Literal(value=1e300)
        ),
    )
    template = GraphIR(steps=(step,), outputs={}, input_declaration=PortNamespaceDeclaration())
    with pytest.raises(GraphRuntimeError, match='requires finite int or float'):
        GraphRun(template, given={}).step()


def test_lowering_cannot_return_plain_evaluation() -> None:
    """A computed Python value is not a provenance node the graph can return."""
    with pytest.raises(GraphTypeCheckError, match='cannot return a plain Python value'):
        expressions.plain_output.build()


def _alias_graph() -> GraphIR:
    """Build a graph aliasing one input through an expression into a task."""
    return GraphIR(
        steps=(
            ExprStep(
                id=_PRODUCER_ID,
                name='alias',
                expression=Reference(path='value'),
                input_type=NamespaceType(fields=(('value', LeafType(types=(int,))),)),
            ),
            ProcessTask(id=_CONSUMER_ID, name='doubled', spec=tasks.add._task_spec, inputs={'y': 2}),
        ),
        dependencies=(
            Dependency(Source.GRAPH_INPUT, _PRODUCER_ID, 'x', 'value'),
            Dependency(source=_PRODUCER_ID, target=_CONSUMER_ID, source_port='result', target_port='x'),
        ),
        outputs={'result': Endpoint(step=_CONSUMER_ID, port='result')},
        input_declaration=PortNamespaceDeclaration(fields=(('x', LeafPortDeclaration(types=(int,))),)),
        identifier='test:expression-alias',
    )


def _literal_graph() -> GraphIR:
    """Build a graph feeding a literal expression into a task."""
    return GraphIR(
        steps=(
            ExprStep(id=_PRODUCER_ID, name='five', expression=Literal(value=5)),
            ProcessTask(id=_CONSUMER_ID, name='doubled', spec=tasks.add._task_spec, inputs={'y': 2}),
        ),
        dependencies=(Dependency(source=_PRODUCER_ID, target=_CONSUMER_ID, source_port='result', target_port='x'),),
        outputs={'result': Endpoint(step=_CONSUMER_ID, port='result')},
        input_declaration=PortNamespaceDeclaration(fields=()),
        identifier='test:expression-literal',
    )


def test_expression_json_roundtrip() -> None:
    """Stored declarations rebuild the same typed expressions."""
    for template in (_alias_graph(), _literal_graph()):
        rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
        assert rebuilt == template
        expressions = [step.expression for step in rebuilt.steps if isinstance(step, ExprStep)]
        assert len(expressions) == 1
        assert isinstance(expressions[0], (Literal, Reference))


@pytest.mark.parametrize('value', [float('inf'), float('nan'), [1], {'x': 1}])
def test_invalid_literal(value: object) -> None:
    """Serialized constants cannot bypass the scalar literal contract."""
    with pytest.raises(GraphTypeCheckError, match='finite plain scalar'):
        load_expression({'kind': 'literal', 'value': value})


def test_expression_rejects_unknown_input() -> None:
    """A typo in an expression's input path fails before scheduling."""
    with pytest.raises(GraphTypeCheckError, match='does not name a declared input'):
        ExprStep(id=_PRODUCER_ID, name='alias', expression=Reference(path='missing'))


@pytest.mark.parametrize('value', ['five', b'five'])
def test_expression_result_type_checks_wiring(value: str | bytes) -> None:
    """A process input cannot accept an incompatible native result."""
    with pytest.raises(GraphTypeCheckError, match='incompatible types'):
        GraphIR(
            steps=(
                ExprStep(id=_PRODUCER_ID, name='text', expression=Literal(value=value)),
                ProcessTask(id=_CONSUMER_ID, name='doubled', spec=tasks.add._task_spec, inputs={'y': 2}),
            ),
            dependencies=(Dependency(source=_PRODUCER_ID, target=_CONSUMER_ID, source_port='result', target_port='x'),),
            outputs={},
            input_declaration=PortNamespaceDeclaration(),
        )


def _native_chain(target_type: type) -> GraphIR:
    """Wire a bytes literal into a second expression step through a native input."""
    return GraphIR(
        steps=(
            ExprStep(id=_PRODUCER_ID, name='literal', expression=Literal(value=b'abc')),
            ExprStep(
                id=_CONSUMER_ID,
                name='copy',
                expression=Reference(path='value'),
                input_type=NamespaceType(fields=(('value', LeafType(types=(target_type,))),)),
            ),
        ),
        dependencies=(Dependency(source=_PRODUCER_ID, target=_CONSUMER_ID, source_port='result', target_port='value'),),
        outputs={},
        input_declaration=PortNamespaceDeclaration(),
    )


def test_native_expression_wiring_and_checkpoint() -> None:
    """A value with no stored node type survives templates, wiring, and scheduler checkpoints."""
    template = _native_chain(bytes)
    rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
    assert rebuilt == template
    state = GraphRun(rebuilt, given={})
    assert not state.step().starts
    payload = CheckpointPayload({'run': state.to_dict()})
    saved = _checkpoint_pickle.loads_unsafe(_checkpoint_pickle.dumps(payload))['run']
    restored = GraphRun.from_dict(rebuilt, state.given, saved)
    assert restored.passed == {_PRODUCER_ID: {'result': b'abc'}, _CONSUMER_ID: {'result': b'abc'}}
    assert not restored.step().starts


def test_expression_edge_checks_native_types() -> None:
    """A type absent from the ORM type map is not treated as unconstrained."""
    with pytest.raises(GraphTypeCheckError, match='`bytes` cannot feed `str`'):
        _native_chain(str)


@pytest.mark.parametrize('value', [5, b'abc'])
def test_plain_expression_cannot_be_graph_output(value: int | bytes) -> None:
    """A graph can return an existing node but cannot create one from an expression result."""
    with pytest.raises(GraphTypeCheckError, match='cannot return a plain Python value'):
        GraphIR(
            steps=(ExprStep(id=_PRODUCER_ID, name='five', expression=Literal(value=value)),),
            outputs={'result': Endpoint(step=_PRODUCER_ID, port='result')},
            input_declaration=PortNamespaceDeclaration(),
        )


def test_expression_distinguishes_none_from_absence() -> None:
    """A nullable type admits explicit None, not an absent input."""
    nullable = LeafType(types=(type(None),))
    alias = ExprStep(
        id=_PRODUCER_ID,
        name='alias',
        expression=Reference(path='value'),
        input_type=NamespaceType(fields=(('value', nullable),)),
    )
    template = GraphIR(
        steps=(alias,),
        dependencies=(Dependency(Source.GRAPH_INPUT, _PRODUCER_ID, 'value', 'value'),),
        outputs={},
        input_declaration=PortNamespaceDeclaration(fields=(('value', LeafPortDeclaration(types=(type(None),))),)),
    )
    assert alias.output_type.select('result') == nullable
    state = GraphRun(template, given={'value': None})
    assert not state.step().starts
    assert state.passed == {_PRODUCER_ID: {'result': None}}
    with pytest.raises(GraphRuntimeError, match='expression input `value` was not supplied'):
        GraphRun(template, given={}).step()


def test_omittable_input_cannot_feed_an_expression() -> None:
    """Presence is checked on the incoming port, not on the expression type."""
    template = _alias_graph()
    with pytest.raises(GraphTypeCheckError, match='may supply no value to an expression input'):
        GraphIR(
            steps=template.steps,
            dependencies=template.dependencies,
            outputs=template.outputs,
            input_declaration=PortNamespaceDeclaration(
                fields=(('x', LeafPortDeclaration(types=(int,), required=False)),)
            ),
        )


def test_field_default_does_not_fill_omitted_namespace() -> None:
    """An absent parent namespace does not make its defaulted field available to an expression."""
    alias = ExprStep(
        id=_PRODUCER_ID,
        name='alias',
        expression=Reference(path='value'),
        input_type=NamespaceType(fields=(('value', LeafType(types=(int,))),)),
    )
    settings = PortNamespaceDeclaration(
        required=False, fields=(('value', LeafPortDeclaration(types=(int,), required=False, default=2)),)
    )
    with pytest.raises(GraphTypeCheckError, match='may supply no value to an expression input'):
        GraphIR(
            steps=(alias,),
            dependencies=(Dependency(Source.GRAPH_INPUT, _PRODUCER_ID, 'settings.value', 'value'),),
            outputs={},
            input_declaration=PortNamespaceDeclaration(fields=(('settings', settings),)),
        )


def test_expression_evaluation_wiring() -> None:
    """An expression computes an argument for the consumer."""
    template = _alias_graph()
    state = GraphRun(template, given={'x': 2})
    step = state.step()
    assert state.passed == {_PRODUCER_ID: {'result': 2}}
    assert [start.instance for start in step.starts] == ['doubled']
    assert step.starts[0].inputs == {'y': 2, 'x': 2}


def test_expression_checkpoint_restoration_without_reexecution() -> None:
    """A restored scheduler keeps expression state instead of evaluating again."""
    template = _literal_graph()
    state = GraphRun(template, given={})
    state.step()
    assert state.passed == {_PRODUCER_ID: {'result': 5}}
    restored = GraphRun.from_dict(template, state.given, state.to_dict())
    assert restored.passed == {_PRODUCER_ID: {'result': 5}}
    assert restored.instances == state.instances
    assert restored.step().starts == []


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('source', ['literal', 'input'])
def test_expression_no_child_dispatch(source: str) -> None:
    """Evaluating an expression does not dispatch a child; only the consuming task does."""
    template, given = (_literal_graph(), {}) if source == 'literal' else (_alias_graph(), {'x': 5})
    launch = GraphProcess._launch_inputs(template, given)
    outputs, node = run_get_node(GraphProcess, **launch)
    assert node.is_finished_ok
    assert outputs['result'].value == 7
    assert len(node.called) == 1


@pytest.mark.usefixtures('aiida_profile_clean')
def test_expression_can_return_existing_node() -> None:
    """A node alias can cross the graph boundary without creating a new node."""
    declaration = PortNamespaceDeclaration(fields=(('value', LeafPortDeclaration(types=(orm.Int,))),))
    template = GraphIR(
        steps=(
            ExprStep(
                id=_PRODUCER_ID, name='alias', expression=Reference(path='value'), input_type=value_type_of(declaration)
            ),
        ),
        dependencies=(Dependency(Source.GRAPH_INPUT, _PRODUCER_ID, 'value', 'value'),),
        outputs={'result': Endpoint(step=_PRODUCER_ID, port='result')},
        input_declaration=declaration,
        identifier='test:expression-node-alias',
    )
    value = orm.Int(5).store()
    outputs, node = run_get_node(GraphProcess, **GraphProcess._launch_inputs(template, {'value': value}))
    assert node.is_finished_ok
    assert outputs['result'].uuid == value.uuid
    assert not node.called


def test_expression_alias_preserves_readonly() -> None:
    """An alias carries its source permission, so it cannot feed a writable input."""
    with pytest.raises(GraphTypeCheckError, match='read-only binding to mutable input'):
        GraphIR(
            steps=(
                ExprStep(
                    id=_PRODUCER_ID,
                    name='alias',
                    expression=Reference(path='structure'),
                    input_type=NamespaceType(fields=(('structure', LeafType(types=(orm.StructureData,))),)),
                ),
                ProcessTask(id=_CONSUMER_ID, name='do', spec=expand._task_spec),
            ),
            dependencies=(
                Dependency(Source.GRAPH_INPUT, _PRODUCER_ID, 'structure', 'structure'),
                Dependency(source=_PRODUCER_ID, target=_CONSUMER_ID, source_port='result', target_port='structure'),
            ),
            outputs={'result': Endpoint(step=_CONSUMER_ID, port='result')},
            input_declaration=PortNamespaceDeclaration(
                fields=(('structure', LeafPortDeclaration(types=(orm.StructureData,))),)
            ),
            identifier='test:expression-readonly',
        )


@pytest.mark.parametrize('factory', [expressions.ordered_operand, expressions.ordered_argument])
def test_eager_expression_precedes_nested_task(factory: GraphHandle) -> None:
    template = GraphIR.from_dict(json.loads(json.dumps(factory.build().to_dict())))
    [order] = [edge for edge in template.dependencies if isinstance(edge, OrderDependency)]
    assert isinstance(template.step(order.source), ExprStep)
    assert isinstance(template.step(order.target), ProcessTask)
    assert all(edge.source != order.source for edge in template.incoming(order.target))

    failed = GraphRun(template, given={'value': 6, 'divisor': 0})
    with pytest.raises(GraphRuntimeError, match='divide by zero'):
        failed.step()
    assert order.target not in failed.instances

    run = GraphRun(template, given={'value': 6, 'divisor': 2})
    [start] = run.step().starts
    assert start.step.id == order.target
    assert run.passed[order.source] == {'result': 3}


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('factory', [expressions.ordered_operand, expressions.ordered_argument])
def test_ordered_expression_runs_without_a_child_process(factory: GraphHandle) -> None:
    outputs, node = run_get_node(factory, value=6, divisor=2)
    assert node.is_finished_ok
    assert outputs['result'].value == 10
    assert len(node.called) == 2


def test_emitted_operands_are_reused_across_dispatch_boundaries() -> None:
    """Each later expression reads the earlier result instead of recomputing its subtree."""
    template = GraphIR.from_dict(expressions.two_dispatch_boundaries.build().to_dict())
    quotient, first, subtotal, second, product, _ = template.steps

    for step, left, right in ((subtotal, quotient, first), (product, subtotal, second)):
        assert isinstance(step, ExprStep)
        assert isinstance(step.expression, BinaryOperation)
        assert isinstance(step.expression.left, Reference)
        assert isinstance(step.expression.right, Reference)
        assert {edge.source for edge in template.incoming(step.id)} == {left.id, right.id}

    assert {edge for edge in template.dependencies if isinstance(edge, OrderDependency)} == {
        OrderDependency(source=quotient.id, target=first.id),
        OrderDependency(source=subtotal.id, target=second.id),
    }


def test_waiting_expression_blocks_later_nested_task() -> None:
    template = expressions.waiting_operand.build()
    run = GraphRun(template, given={'value': 6, 'divisor': 2})
    [start] = run.step().starts
    assert start.inputs == {'x': 6, 'y': 0}


def test_splitting_at_a_task_call_preserves_deferred_operand() -> None:
    template = expressions.ordered_conditional.build()
    run = GraphRun(template, given={'value': 6, 'divisor': 0, 'flag': False})
    [start] = run.step().starts
    assert start.inputs == {'x': 6, 'y': 1}


def test_independent_nested_tasks_can_start_together() -> None:
    template = expressions.independent_nested_calls.build()
    run = GraphRun(template, given={'value': 6})
    assert [start.inputs for start in run.step().starts] == [{'x': 6, 'y': 1}, {'x': 6, 'y': 2}]


@pytest.mark.usefixtures('aiida_profile_clean')
def test_step_identity_does_not_depend_on_its_label() -> None:
    template = expressions.expression_name_collision.build()
    previous, task, evaluation, consumer = template.steps
    assert isinstance(evaluation, ExprStep)
    assert isinstance(task, ProcessTask)
    assert task.name == evaluation.name == 'expression_2'
    assert task.id != evaluation.id
    with pytest.raises(KeyError, match='multiple steps labeled'):
        template.step('expression_2')

    restored = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
    assert restored.predecessors(evaluation.id) == {previous.id, task.id}
    assert restored.predecessors(consumer.id) == {evaluation.id}
    outputs, node = run_get_node(GraphProcess, **GraphProcess._launch_inputs(restored, {'value': 2}))
    assert node.is_finished_ok
    assert outputs['result'].value == 5
    assert len(node.called) == 2


def test_member_keyword_order_survives_serialization() -> None:
    template = expressions.reversed_keywords.build()
    loaded = GraphIR.from_dict(json.loads(json.dumps(template.to_dict(), sort_keys=True)))
    expression = loaded.steps[0].expression
    assert isinstance(expression, MemberCall)
    assert list(expression.arguments) == ['signed', 'byteorder', 'length']
    with pytest.raises(GraphRuntimeError, match='divide by zero'):
        GraphRun(loaded, given={'value': 1, 'zero': 0, 'values': [9]}).step()
