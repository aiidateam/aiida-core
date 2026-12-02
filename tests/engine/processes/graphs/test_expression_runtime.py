###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Runtime contracts for inline expression steps."""

import ast
import json

import pytest

from aiida import orm
from aiida.common.exceptions import GraphLanguageError, GraphRuntimeError, GraphTypeCheckError
from aiida.engine import _checkpoint_pickle
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs import lowering, source_ir
from aiida.engine.processes.graphs.expressions import (
    BinaryOperation,
    BinaryOperator,
    InlineType,
    Literal,
    MemberCall,
    Reference,
    load_expression,
)
from aiida.engine.processes.graphs.ir import (
    Dependency,
    Endpoint,
    GraphIR,
    InlineExpression,
    ProcessTask,
    Route,
)
from aiida.engine.processes.graphs.lowering import GraphHandle
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.engine.processes.graphs.run import GraphRun
from aiida.engine.processes.graphs.shapes import LeafShape, LeafType, NamespaceShape, NamespaceType, value_type_of
from aiida.engine.processes.persistence import CheckpointPayload
from tests.engine.processes.graphs.programs import expressions, tasks
from tests.engine.processes.graphs.programs.mutability import expand

pytestmark = pytest.mark.presto


def test_bind_assignment_keeps_mixed_expression_tree() -> None:
    """Binding preserves calls as operands, before allocating any step names or wiring."""
    definition = expressions.mixed_expression._definition
    state = lowering._LoweringState(definition, stack=(definition.key,))
    function = lowering._parse_function(definition)
    lowering._declare_graph_inputs(state, function)
    statement = next(node for node in function.body if isinstance(node, ast.Assign))

    assignment = lowering._bind_assignment(state, statement, rebind=False)

    assert assignment.targets == ('computed',)
    assert isinstance(assignment.value, source_ir.PythonOperation)
    assert assignment.value.value_type == LeafType(types=(int,))
    assert isinstance(assignment.value.right, source_ir.PythonOperation)
    call = assignment.value.right.right
    assert isinstance(call, source_ir.ProcessCallExpression)
    assert call.name == 'add'
    assert call.arguments == (
        source_ir.InputBinding(
            path='x', value=source_ir.BindingReference(name='value', value_type=LeafType(types=(int,)))
        ),
        source_ir.InputBinding(path='y', value=Literal(value=2)),
    )
    assert not state.tasks
    assert not state.dependencies
    assert not state.used
    assert not any(state.inputs.values())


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
    inline = [step for step in template.tasks if isinstance(step, InlineExpression)]
    assert len(inline) == evaluations
    assert all(isinstance(step.expression, BinaryOperation) for step in inline)
    if declaration is expressions.mixed_expression:
        assert isinstance(inline[0].expression.right, BinaryOperation)
    assert GraphIR.from_dict(json.loads(json.dumps(template.to_dict()))) == template
    given = {} if declaration is expressions.arithmetic_expression else {'value': 4}
    outputs, node = run_get_node(declaration, **given)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == processes


def test_bind_builtin_member_keeps_process_call_operand() -> None:
    """Bind member calls without wiring their nested process calls."""
    definition = expressions.member_expression._definition
    state = lowering._LoweringState(definition, stack=(definition.key,))
    function = lowering._parse_function(definition)
    lowering._declare_graph_inputs(state, function)
    statement = next(node for node in function.body if isinstance(node, ast.Return))
    assert isinstance(statement.value, ast.Call)

    outer = lowering._bind_expression(state, statement.value.keywords[0].value, allow_call=True)

    assert isinstance(outer, MemberCall)
    assert outer.member == 'bit_length'
    assert isinstance(outer.receiver, MemberCall)
    assert outer.receiver.member == 'bit_count'
    assert isinstance(outer.receiver.receiver, source_ir.PythonOperation)
    assert isinstance(outer.receiver.receiver.left, source_ir.ProcessCallExpression)
    assert not state.tasks
    assert not state.dependencies


@pytest.mark.usefixtures('aiida_profile_clean')
def test_lower_and_evaluate_builtin_members() -> None:
    """A method chain stays inline even when its receiver depends on a task."""
    template = expressions.member_expression.build()
    inline = [step for step in template.tasks if isinstance(step, InlineExpression)]
    assert len(inline) == 2
    outer = inline[0].expression
    assert isinstance(outer, MemberCall)
    assert outer.receiver_type is InlineType.INT
    assert outer.member == 'bit_length'
    assert isinstance(outer.receiver, MemberCall)
    assert outer.receiver.member == 'bit_count'
    assert isinstance(outer.receiver.receiver, BinaryOperation)
    assert GraphIR.from_dict(json.loads(json.dumps(template.to_dict()))) == template

    outputs, node = run_get_node(expressions.member_expression, value=5)
    assert node.is_finished_ok
    assert outputs['result'].value == 4
    assert len(node.called) == 2


@pytest.mark.parametrize('value', [258, -2])
def test_member_argument_binding(value: int) -> None:
    """Positional and keyword syntax bind to the same parameter mapping used by the runner."""
    template = expressions.encode_integer.build()
    inline = template.tasks[0]
    assert isinstance(inline, InlineExpression)
    assert isinstance(inline.expression, MemberCall)
    assert inline.expression.arguments == {
        'length': Literal(value=2),
        'byteorder': Literal(value='little'),
        'signed': Literal(value=True),
    }
    state = GraphRun(GraphIR.from_dict(template.to_dict()), given={'value': value})
    assert not state.step().starts
    assert state.passed[inline.name]['result'] == value.to_bytes(2, 'little', signed=True)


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
    assert restored.passed == {'inline': {'result': (-5, 1)}}


def test_is_integer_follows_python_version() -> None:
    """Reject is_integer before Python 3.12 instead of inventing an older signature."""
    if not hasattr(int, 'is_integer'):
        with pytest.raises(GraphLanguageError, match=r'int\.is_integer.*requires Python 3\.12'):
            expressions.integer_is_integer.build()
        return
    template = GraphIR.from_dict(expressions.integer_is_integer.build().to_dict())
    state = GraphRun(template, given={'value': 5})
    assert not state.step().starts
    assert state.passed['inline']['result'] is True


def test_member_reports_value_dependent_failure() -> None:
    """A value too large for the requested byte length fails in the evaluator."""
    template = expressions.encode_integer.build()
    with pytest.raises(GraphRuntimeError, match=r'inline member `int.to_bytes` failed'):
        GraphRun(template, given={'value': 65536}).step()


@pytest.mark.parametrize(
    ('declaration', 'message'),
    [
        (expressions.unsupported_member, '__int__.*is not supported'),
        (expressions.invalid_member_arguments, 'invalid arguments for inline member'),
        (expressions.invalid_member_argument_type, r'`int.to_bytes` argument `length` requires non-nullable `int`'),
        (expressions.invalid_property_receiver, 'require a receiver with a supported builtin type'),
        (expressions.invalid_class_member, 'requires an integer instance'),
        (expressions.invalid_from_bytes_argument, r'`int.from_bytes` argument `bytes` requires non-nullable `bytes`'),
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


def test_property_load_rejects_unregistered_name() -> None:
    """Stored property reads cannot access attributes outside the allowlist."""
    with pytest.raises(GraphTypeCheckError, match='unsupported inline integer property'):
        load_expression({'kind': 'int_property', 'member': '__class__', 'receiver': {'kind': 'literal', 'value': 1}})


def test_member_load_rejects_mistyped_argument() -> None:
    """Stored expressions must also satisfy the registered argument types."""
    template = expressions.encode_integer.build().to_dict()
    template['tasks'][0]['expression']['arguments']['signed'] = {'kind': 'literal', 'value': 1}
    with pytest.raises(GraphTypeCheckError, match=r'argument `signed` requires non-nullable `bool`'):
        GraphIR.from_dict(template)


def test_evaluation_checks_finite_results() -> None:
    """A finite input can still overflow during inline evaluation."""
    step = InlineExpression(
        name='product',
        expression=BinaryOperation(
            operation=BinaryOperator.MULTIPLY, left=Literal(value=1e300), right=Literal(value=1e300)
        ),
    )
    template = GraphIR(tasks=(step,), inputs={}, outputs={}, input_shape=NamespaceShape())
    with pytest.raises(GraphRuntimeError, match='requires finite int or float'):
        GraphRun(template, given={}).step()


def test_lowering_cannot_return_plain_evaluation() -> None:
    """A computed Python value is not a provenance node the graph can return."""
    with pytest.raises(GraphTypeCheckError, match='cannot return a plain inline value'):
        expressions.plain_output.build()


def _alias_graph() -> GraphIR:
    """Build a graph aliasing one input through an expression into a task."""
    return GraphIR(
        tasks=(
            InlineExpression(
                name='alias',
                expression=Reference(path='value'),
                input_type=NamespaceType(fields=(('value', LeafType(types=(int,))),)),
            ),
            ProcessTask(name='doubled', spec=tasks.add._task_spec, inputs={'y': 2}),
        ),
        dependencies=(Dependency(source='alias', target='doubled', source_port='result', target_port='x'),),
        inputs={'x': (Route(task='alias', port='value'),)},
        outputs={'result': Endpoint(task='doubled', port='result')},
        input_shape=NamespaceShape(fields=(('x', LeafShape(types=(int,))),)),
        identifier='test:expression-alias',
    )


def _literal_graph() -> GraphIR:
    """Build a graph feeding a literal expression into a task."""
    return GraphIR(
        tasks=(
            InlineExpression(name='five', expression=Literal(value=5)),
            ProcessTask(name='doubled', spec=tasks.add._task_spec, inputs={'y': 2}),
        ),
        dependencies=(Dependency(source='five', target='doubled', source_port='result', target_port='x'),),
        inputs={},
        outputs={'result': Endpoint(task='doubled', port='result')},
        input_shape=NamespaceShape(fields=()),
        identifier='test:expression-literal',
    )


def test_expression_json_roundtrip() -> None:
    """Stored declarations rebuild the same typed expressions."""
    for template in (_alias_graph(), _literal_graph()):
        rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
        assert rebuilt == template
        expressions = [task.expression for task in rebuilt.tasks if isinstance(task, InlineExpression)]
        assert len(expressions) == 1
        assert isinstance(expressions[0], (Literal, Reference))


def test_load_legacy_inline_shape_as_type() -> None:
    """Old type metadata round-trips without granting the evaluation its own defaults."""
    template = _alias_graph()
    stored = template.to_dict()
    stored['tasks'][0]['input_shape']['fields']['value'].update(required=False, default=2)
    assert GraphIR.from_dict(stored) == template


@pytest.mark.parametrize('value', [float('inf'), float('nan'), [1], {'x': 1}])
def test_invalid_literal(value: object) -> None:
    """Serialized constants cannot bypass the scalar literal contract."""
    with pytest.raises(GraphTypeCheckError, match='finite plain scalar'):
        load_expression({'kind': 'literal', 'value': value})


def test_expression_rejects_unknown_input() -> None:
    """A typo in an expression's input path fails before scheduling."""
    with pytest.raises(GraphTypeCheckError, match='does not name a declared input'):
        InlineExpression(name='alias', expression=Reference(path='missing'))


@pytest.mark.parametrize('value', ['five', b'five'])
def test_expression_result_type_checks_wiring(value: str | bytes) -> None:
    """A process input cannot accept an incompatible native result."""
    with pytest.raises(GraphTypeCheckError, match='incompatible types'):
        GraphIR(
            tasks=(
                InlineExpression(name='text', expression=Literal(value=value)),
                ProcessTask(name='doubled', spec=tasks.add._task_spec, inputs={'y': 2}),
            ),
            dependencies=(Dependency(source='text', target='doubled', source_port='result', target_port='x'),),
            inputs={},
            outputs={},
            input_shape=NamespaceShape(),
        )


def _native_chain(target_type: type) -> GraphIR:
    """Wire a bytes literal into a second inline step through a native input."""
    return GraphIR(
        tasks=(
            InlineExpression(name='literal', expression=Literal(value=b'abc')),
            InlineExpression(
                name='copy',
                expression=Reference(path='value'),
                input_type=NamespaceType(fields=(('value', LeafType(types=(target_type,))),)),
            ),
        ),
        dependencies=(Dependency(source='literal', target='copy', source_port='result', target_port='value'),),
        inputs={},
        outputs={},
        input_shape=NamespaceShape(),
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
    assert restored.passed == {'literal': {'result': b'abc'}, 'copy': {'result': b'abc'}}
    assert not restored.step().starts


def test_expression_edge_checks_native_types() -> None:
    """A type absent from the ORM type map is not treated as unconstrained."""
    with pytest.raises(GraphTypeCheckError, match='`bytes` cannot feed `str`'):
        _native_chain(str)


@pytest.mark.parametrize('value', [5, b'abc'])
def test_plain_expression_cannot_be_graph_output(value: int | bytes) -> None:
    """A graph can return an existing node but cannot create one from an inline result."""
    with pytest.raises(GraphTypeCheckError, match='cannot return a plain inline value'):
        GraphIR(
            tasks=(InlineExpression(name='five', expression=Literal(value=value)),),
            inputs={},
            outputs={'result': Endpoint(task='five', port='result')},
            input_shape=NamespaceShape(),
        )


def test_inline_distinguishes_none_from_absence() -> None:
    """A nullable type admits explicit None, not an absent input."""
    nullable = LeafType(types=(type(None),))
    alias = InlineExpression(
        name='alias', expression=Reference(path='value'), input_type=NamespaceType(fields=(('value', nullable),))
    )
    template = GraphIR(
        tasks=(alias,),
        inputs={'value': (Route(task='alias', port='value'),)},
        outputs={},
        input_shape=NamespaceShape(fields=(('value', LeafShape(types=(type(None),))),)),
    )
    assert alias.output_type.select('result') == nullable
    state = GraphRun(template, given={'value': None})
    assert not state.step().starts
    assert state.passed == {'alias': {'result': None}}
    with pytest.raises(GraphRuntimeError, match='inline input `value` was not supplied'):
        GraphRun(template, given={}).step()


def test_omittable_input_cannot_feed_inline_evaluation() -> None:
    """Presence is checked on the incoming port, not on the inline type."""
    template = _alias_graph()
    with pytest.raises(GraphTypeCheckError, match='may supply no value to an inline input'):
        GraphIR(
            tasks=template.tasks,
            dependencies=template.dependencies,
            inputs=template.inputs,
            outputs=template.outputs,
            input_shape=NamespaceShape(fields=(('x', LeafShape(types=(int,), required=False)),)),
        )


def test_field_default_does_not_fill_omitted_namespace() -> None:
    """An absent parent namespace does not make its defaulted field available inline."""
    alias = InlineExpression(
        name='alias',
        expression=Reference(path='value'),
        input_type=NamespaceType(fields=(('value', LeafType(types=(int,))),)),
    )
    settings = NamespaceShape(required=False, fields=(('value', LeafShape(types=(int,), required=False, default=2)),))
    with pytest.raises(GraphTypeCheckError, match='may supply no value to an inline input'):
        GraphIR(
            tasks=(alias,),
            inputs={'settings.value': (Route(task='alias', port='value'),)},
            outputs={},
            input_shape=NamespaceShape(fields=(('settings', settings),)),
        )


def test_expression_evaluation_wiring() -> None:
    """An alias evaluates inline and wires its value into the consumer."""
    template = _alias_graph()
    state = GraphRun(template, given={'x': 2})
    step = state.step()
    assert state.passed == {'alias': {'result': 2}}
    assert [start.instance for start in step.starts] == ['doubled']
    assert step.starts[0].inputs == {'y': 2, 'x': 2}


def test_expression_checkpoint_restoration_without_reexecution() -> None:
    """A restored scheduler keeps expression state instead of evaluating again."""
    template = _literal_graph()
    state = GraphRun(template, given={})
    state.step()
    assert state.passed == {'five': {'result': 5}}
    restored = GraphRun.from_dict(template, state.given, state.to_dict())
    assert restored.passed == {'five': {'result': 5}}
    assert restored.instances == state.instances
    assert restored.step().starts == []


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('source', ['literal', 'input'])
def test_expression_no_child_dispatch(source: str) -> None:
    """An expression runs inline: only the consuming task dispatches a child."""
    template, given = (_literal_graph(), {}) if source == 'literal' else (_alias_graph(), {'x': 5})
    launch = GraphProcess._launch_inputs(template, given)
    outputs, node = run_get_node(GraphProcess, **launch)
    assert node.is_finished_ok
    assert outputs['result'].value == 7
    assert len(node.called) == 1


@pytest.mark.usefixtures('aiida_profile_clean')
def test_expression_can_return_existing_node() -> None:
    """A node alias can cross the graph boundary without creating a new node."""
    shape = NamespaceShape(fields=(('value', LeafShape(types=(orm.Int,))),))
    template = GraphIR(
        tasks=(InlineExpression(name='alias', expression=Reference(path='value'), input_type=value_type_of(shape)),),
        inputs={'value': (Route(task='alias', port='value'),)},
        outputs={'result': Endpoint(task='alias', port='result')},
        input_shape=shape,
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
            tasks=(
                InlineExpression(
                    name='alias',
                    expression=Reference(path='structure'),
                    input_type=NamespaceType(fields=(('structure', LeafType(types=(orm.StructureData,))),)),
                ),
                ProcessTask(name='do', spec=expand._task_spec),
            ),
            dependencies=(Dependency(source='alias', target='do', source_port='result', target_port='structure'),),
            inputs={'structure': (Route(task='alias', port='structure'),)},
            outputs={'result': Endpoint(task='do', port='result')},
            input_shape=NamespaceShape(fields=(('structure', LeafShape(types=(orm.StructureData,))),)),
            identifier='test:expression-readonly',
        )
