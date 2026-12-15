###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Execution contracts for source graphs."""

import json
import typing as t
from dataclasses import replace

import pytest

from aiida import orm
from aiida.calculations.arithmetic.add import ArithmeticAddCalculation
from aiida.common.exceptions import (
    GraphError,
    GraphLanguageError,
    GraphMaxIterationsError,
    GraphRuntimeError,
    GraphTypeCheckError,
    GraphValidationError,
    MissingRequiredInputsError,
)
from aiida.common.links import LinkType
from aiida.engine import Forward, task
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.ir import BranchControl, Endpoint, GraphCall, GraphIR, LoopControl, StepId
from aiida.engine.processes.graphs.lowering import GraphHandle
from aiida.engine.processes.graphs.port_declarations import LeafPortDeclaration, PortNamespaceDeclaration
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.engine.processes.graphs.run import GraphRun
from aiida.engine.processes.graphs.tasks import FunctionTaskHandle
from aiida.orm.nodes.data.bool import Bool
from aiida.orm.nodes.data.dict import Dict
from aiida.orm.nodes.data.float import Float
from aiida.orm.nodes.data.int import Int
from aiida.orm.nodes.data.singlefile import SinglefileData
from aiida.orm.nodes.process.process import ProcessNode
from aiida.orm.nodes.process.workflow.graph import GraphNode
from tests.engine.processes.graphs.programs import (
    assignments,
    branches,
    calcjobs,
    loops,
    parameters,
    ports,
    shelljobs,
    task_graphs,
    tasks,
    workchains,
)
from tests.engine.processes.graphs.programs import calls as call_programs

pytestmark = pytest.mark.presto


def _roundtrip(declaration: GraphHandle) -> GraphIR:
    """Rebuild one graph template the way a stored declaration node returns it.

    The daemon persists the template in a `graph` `Dict` node and rebuilds it with
    `from_dict` on restarts and loop continuations, so running from `build()` alone
    never exercises that path. The JSON step is the fidelity check: it rejects live
    objects a direct `from_dict(to_dict())` would silently accept but the database
    would mangle, such as tuples, sets, or non-string keys.
    """
    return GraphIR.from_dict(json.loads(json.dumps(declaration.build()._require_template().to_dict())))


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(
            call_programs.multiply_add,
            {'x': 2, 'y': 3, 'z': 4},
            {'result': 10},
            id='multiply-add',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            call_programs.nested_multiply_add,
            {'x': 2, 'y': 3, 'z': 4},
            {'result': 11},
            id='nested-graph',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            call_programs.diamond,
            {'x': 2},
            {'result': 7},
            id='diamond',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            call_programs.chain,
            {'x': 2, 'y': 3},
            {'result': 8},
            id='chain',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            call_programs.spread_bundle,
            {'bundle': {'x': 2, 'y': 3}},
            {'result': 5},
            id='spread',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            call_programs.spread_nested,
            {'bundle': {'config': {'settings': {'count': 2, 'nullable': None}}}},
            {'result': 2},
            id='spread-nested',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            call_programs.forwarded_add,
            {'bundle': {'x': 2, 'y': 3}},
            {'result': 5},
            id='forwarded',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            call_programs.forwarded_nested,
            {'bundle': {'x': 2, 'y': 3, 'z': 4}},
            {'result': 11},
            id='forwarded-nested',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            call_programs.forwarded_exclude,
            {'bundle': {'x': 2}},
            {'result': 4},
            id='forwarded-exclude',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            call_programs.forwarded_alias,
            {'bundle': {'x': 2, 'y': 3}},
            {'result': 5},
            id='forwarded-alias',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            call_programs.generic_chain,
            {'x': 2, 'y': 3},
            {'result': 4},
            id='generic-chain',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            call_programs.generic_mixed,
            {'x': 2, 'y': 2.5},
            {'result': 4.5},
            id='generic-mixed',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            call_programs.namespaced_call,
            {'x': 1, 'y': 2},
            {'result': 3},
            id='namespaced',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            call_programs.positional_task_arguments,
            {'value': 2},
            {'result': 3},
            id='positional-arguments',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            call_programs.reused_partial,
            {'x': 2},
            {'result': 8},
            id='reused-partial',
            marks=pytest.mark.xfail(strict=True, reason='parity:partial'),
        ),
        pytest.param(
            call_programs.partial_computed_input,
            {'x': 2},
            {'result': 5},
            id='partial-task-input',
            marks=pytest.mark.xfail(strict=True, reason='parity:partial'),
        ),
        pytest.param(
            call_programs.partial_subgraph,
            {'x': 2, 'z': 5},
            {'result': 11},
            id='partial-subgraph',
            marks=pytest.mark.xfail(strict=True, reason='parity:partial'),
        ),
        pytest.param(
            call_programs.partial_namespace,
            {'count': 5},
            {'result': 5},
            id='partial-namespace',
            marks=pytest.mark.xfail(strict=True, reason='parity:partial'),
        ),
        pytest.param(
            call_programs.partial_in_loop,
            {'start': 3, 'total': 0},
            {'result': 12},
            id='partial-in-loop',
            marks=pytest.mark.xfail(strict=True, reason='parity:partial'),
        ),
        pytest.param(
            call_programs.partial_keeps_initial_loop_value,
            {'start': 3, 'total': 0},
            {'result': 9},
            id='partial-keeps-initial-loop-value',
            marks=pytest.mark.xfail(strict=True, reason='parity:partial'),
        ),
        pytest.param(
            ports.direct_result,
            {'value': 2},
            {'result': 12},
            id='direct-result',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            ports.named,
            {'x': 2, 'y': 3},
            {'total': 5, 'product': 6},
            id='named-outputs',
            marks=pytest.mark.xfail(strict=True, reason='parity:structured-outputs'),
        ),
        pytest.param(
            ports.selected,
            {'config': {'settings': {'count': 2, 'nullable': None}}},
            {'result': 3},
            id='namespace-field',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            ports.selected_field,
            {'settings': {}},
            {'result': 3},
            id='namespace-field-default',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            ports.flat_model,
            {'config': {'nullable': None}},
            {'result': 6},
            id='pydantic-flat-model',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            ports.point_model,
            {'config': {'label': 'ab'}},
            {'result': 4},
            id='namedtuple-flat-model',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            ports.flat_model_defaulted,
            {},
            {'result': 13},
            id='pydantic-instance-default',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            ports.wired,
            {'config': {'settings': {'count': 5, 'nullable': None}, 'label': 'ab'}},
            {'result': 6},
            id='wired-namespace',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            ports.config_leaves,
            {'config': {'settings': {'count': 5, 'nullable': None}, 'label': 'ab'}},
            {'count': 6, 'label': 'ab'},
            id='namespace-leaves',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            ports.literal_dictionary,
            {},
            {'result': 42},
            id='dictionary-literal',
            marks=pytest.mark.xfail(strict=True, reason='parity:structured-outputs'),
        ),
        pytest.param(
            ports.computed_dict_value,
            {'value': 42},
            {'result': 42},
            id='dictionary-computed',
            marks=pytest.mark.xfail(strict=True, reason='parity:structured-outputs'),
        ),
        pytest.param(
            ports.dictionary_input,
            {'values': {'answer': 42}},
            {'result': 42},
            id='dictionary-leaf',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            ports.summarize,
            {'values': [2.0, 4.0, 4.0, 4.0, 5.0, 5.0, 7.0, 9.0]},
            {'mean': 5.0, 'stdev': 2.0},
            id='plain-python-body',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            ports.input_passthrough,
            {'value': 4},
            {'result': 4},
            id='input-passthrough',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            ports.single_named_scalar,
            {'value': 2},
            {'only': 2},
            id='single-named-scalar',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            ports.single_named_mapping,
            {'value': 2},
            {'only': 2},
            id='single-named-mapping',
            marks=pytest.mark.xfail(strict=True, reason='parity:structured-outputs'),
        ),
        pytest.param(
            branches.external_choice,
            {'value': 2, 'condition': True},
            {'result': 3},
            id='external-true',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            branches.external_choice,
            {'value': 2, 'condition': False},
            {'result': 4},
            id='external-false',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            branches.nested_plain,
            {'value': 2, 'flag': True, 'flip': True},
            {'result': 11},
            id='nested-plain-both',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            branches.nested_plain,
            {'value': 2, 'flag': True, 'flip': False},
            {'result': 3},
            id='nested-plain-inner',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            branches.nested_plain,
            {'value': 2, 'flag': False, 'flip': True},
            {'result': 4},
            id='nested-plain-outer',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            branches.nested_alias_call,
            {'value': 2, 'other': 5, 'flag': True, 'flip': True},
            {'result': 2},
            id='nested-alias-first',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            branches.nested_alias_call,
            {'value': 2, 'other': 5, 'flag': True, 'flip': False},
            {'result': 5},
            id='nested-alias-second',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            branches.nested_alias_call,
            {'value': 2, 'other': 5, 'flag': False, 'flip': True},
            {'result': 3},
            id='nested-alias-call',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            branches.nested_namespace,
            {'value': 2, 'flag': True, 'flip': False},
            {'result': 4},
            id='nested-namespace-inner',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            branches.nested_namespace,
            {'value': 2, 'flag': False, 'flip': True},
            {'result': 5},
            id='nested-namespace-outer',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            branches.nested_overwrite_missing_inner_else,
            {'value': 2, 'flag': True, 'flip': True},
            {'result': 4},
            id='nested-overwrite-taken',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            branches.nested_overwrite_missing_inner_else,
            {'value': 2, 'flag': True, 'flip': False},
            {'result': 3},
            id='nested-overwrite-inner-skipped',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            branches.nested_overwrite_missing_inner_else,
            {'value': 2, 'flag': False, 'flip': True},
            {'result': 3},
            id='nested-overwrite-outer-skipped',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            branches.namespaced_choice,
            {'value': 2, 'condition': True},
            {'result': 3},
            id='namespaced-true',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            branches.namespaced_choice,
            {'value': 2, 'condition': False},
            {'result': 4},
            id='namespaced-false',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            branches.computed_choice,
            {'value': 2},
            {'result': 3},
            id='computed-true',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            branches.computed_choice,
            {'value': -2},
            {'result': 0},
            id='computed-false',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            branches.direct_condition,
            {'value': 2},
            {'result': 3},
            id='direct-true',
            marks=pytest.mark.xfail(strict=True, reason='parity:bug-predicate-dispatch'),
        ),
        pytest.param(
            branches.direct_condition,
            {'value': -2},
            {'result': 0},
            id='direct-false',
            marks=pytest.mark.xfail(strict=True, reason='parity:bug-predicate-dispatch'),
        ),
        pytest.param(
            loops.countdown,
            {'value': 3, 'condition': True},
            {'result': 0},
            id='loop',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            loops.countdown_call,
            {'value': 3},
            {'result': 0},
            id='loop-call',
            marks=pytest.mark.xfail(strict=True, reason='parity:bug-predicate-dispatch'),
        ),
        pytest.param(
            loops.countdown_call,
            {'value': -2},
            {'result': -2},
            id='loop-call-zero',
            marks=pytest.mark.xfail(strict=True, reason='parity:bug-predicate-dispatch'),
        ),
        pytest.param(
            loops.namespaced_loop,
            {'value': 3},
            {'result': 0},
            id='loop-namespaced',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            loops.aliased_countdown,
            {'value': 3},
            {'value': 0, 'previous': 1},
            id='loop-aliased',
            marks=pytest.mark.xfail(strict=True, reason='parity:structured-outputs'),
        ),
        pytest.param(
            loops.aliased_countdown,
            {'value': -2},
            {'value': -2, 'previous': -1},
            id='loop-aliased-skipped',
            marks=pytest.mark.xfail(strict=True, reason='parity:structured-outputs'),
        ),
        pytest.param(
            branches.field_select_arm,
            {'value': 2, 'flag': True},
            {'result': 5},
            id='branch-field-true',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            branches.field_select_arm,
            {'value': 2, 'flag': False},
            {'result': 6},
            id='branch-field-false',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            branches.forward_pair,
            {'value': 2},
            {'result': 11},
            id='branch-namespace-forward',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            branches.alias_namespace_single,
            {'first': {'x': 1}, 'second': {'x': 2}, 'flag': True},
            {'result': 1},
            id='branch-namespace-single-true',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            branches.alias_namespace_single,
            {'first': {'x': 1}, 'second': {'x': 2}, 'flag': False},
            {'result': 2},
            id='branch-namespace-single-false',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            branches.field_select_namespace_arm,
            {
                'first': {'settings': {'count': 3, 'nullable': None}},
                'second': {'settings': {'count': 4, 'nullable': None}},
                'flag': True,
            },
            {'result': 3},
            id='branch-field-namespace-true',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            branches.field_select_namespace_arm,
            {
                'first': {'settings': {'count': 3, 'nullable': None}},
                'second': {'settings': {'count': 4, 'nullable': None}},
                'flag': False,
            },
            {'result': 4},
            id='branch-field-namespace-false',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            branches.loop_arm_namespace,
            {'value': 2, 'flag': True},
            {'result': 2},
            id='branch-loop-namespace-true',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            branches.loop_arm_namespace,
            {'value': 2, 'flag': False},
            {'result': 3},
            id='branch-loop-namespace-false',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            loops.loop_nullable_namespace,
            {'first': {'count': 3, 'nullable': None}, 'second': {'count': 4, 'nullable': None}, 'rounds': 2},
            {'result': 4},
            id='loop-namespace-nullable',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            assignments.tuple_assignment,
            {'x': 2, 'y': 3},
            {'result': 1},
            id='tuple-unpacking',
            marks=pytest.mark.xfail(strict=True, reason='parity:unpacking'),
        ),
        pytest.param(
            assignments.aliased_assignment,
            {'value': 2},
            {'result': 6},
            id='aliased-assignment',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(parameters.signed_literals, {}, {'result': -2}, id='signed-literals'),
        pytest.param(
            parameters.optional_collection,
            {'values': [1, 2]},
            {'result': 3},
            id='optional-list',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            parameters.optional_collection,
            {'values': None},
            {'result': 0},
            id='optional-none',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            parameters.factory_defaults,
            {'settings': {}},
            {'result': 0},
            id='factory-defaults',
            marks=pytest.mark.xfail(strict=True, reason='parity:graph-defaults'),
        ),
        pytest.param(
            parameters.default_parameter,
            {},
            {'result': 3},
            id='parameter-default-filled',
            marks=pytest.mark.xfail(strict=True, reason='parity:graph-defaults'),
        ),
        pytest.param(
            parameters.default_parameter,
            {'value': 5},
            {'result': 6},
            id='parameter-default-overridden',
            marks=pytest.mark.xfail(strict=True, reason='parity:graph-defaults'),
        ),
        pytest.param(parameters.keyword_only_parameter, {'value': 2}, {'result': 3}, id='keyword-only'),
        pytest.param(
            parameters.keyword_only_after_default,
            {'value': 2},
            {'result': 3},
            id='keyword-only-default-filled',
            marks=pytest.mark.xfail(strict=True, reason='parity:graph-defaults'),
        ),
        pytest.param(
            parameters.keyword_only_after_default,
            {'count': 5, 'value': 2},
            {'result': 7},
            id='keyword-only-default-overridden',
            marks=pytest.mark.xfail(strict=True, reason='parity:graph-defaults'),
        ),
        pytest.param(parameters.positional_only_parameter, {'value': 2}, {'result': 3}, id='positional-only'),
        pytest.param(
            ports.nullable_return,
            {'value': 3},
            {'result': 3},
            id='return-nullable-value',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            ports.nullable_return,
            {},
            {},
            id='return-nullable-none',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            ports.nullable_forward,
            {'value': 3},
            {'result': 3},
            id='forward-nullable-value',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            ports.nullable_forward,
            {},
            {},
            id='forward-nullable-none',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            ports.nullable_chain,
            {'value': 3},
            {'result': 3},
            id='chain-nullable-value',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            ports.nullable_chain,
            {},
            {},
            id='chain-nullable-none',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            workchains.forward_optional_field,
            {'bundle': {'x': 1, 'y': 2}},
            {'result': 2},
            id='forward-optional-given',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            workchains.forward_optional_field,
            {'bundle': {'x': 1}},
            {},
            id='forward-optional-omitted',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            loops.never_entered_optional,
            {'rounds': 1},
            {'direct': 1, 'wired': 1},
            id='loop-optional-run',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            loops.never_entered_optional,
            {'rounds': 0, 'value': 3},
            {'direct': 3, 'wired': 3},
            id='loop-optional-skipped-value',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            loops.never_entered_optional,
            {'rounds': 0},
            {},
            id='loop-optional-skipped-none',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            ports.unrestricted_return,
            {'value': 3},
            {'result': 3},
            id='return-unrestricted-value',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            ports.unrestricted_return,
            {'value': None},
            {},
            id='return-unrestricted-none',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            workchains.select_declared,
            {'x': 2, 'y': 3, 'flag': True},
            {'result': 5},
            id='branch-declared-true',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            workchains.select_declared,
            {'x': 2, 'y': 3, 'flag': False},
            {'result': 6},
            id='branch-declared-false',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            workchains.forward_declared,
            {'x': 2, 'y': 3},
            {'result': 11},
            id='forward-declared',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
    ],
)
@pytest.mark.parametrize('serialized', [pytest.param(False, id='declaration'), pytest.param(True, id='serialized')])
def test_supported_graph_syntax_executes(
    declaration: GraphHandle, inputs: dict[str, t.Any], expected: dict[str, int], serialized: bool
) -> None:
    """Supported declarations and their JSON representations return exact named values."""
    if serialized:
        spec = _roundtrip(declaration)
        outputs, node = run_get_node(GraphProcess, **GraphProcess._launch_inputs(spec, inputs))
    else:
        outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert {name: value.value for name, value in outputs.items()} == expected


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_call_site_aliases_become_provenance_labels() -> None:
    spec = _roundtrip(call_programs.named_calls)
    outputs, node = run_get_node(GraphProcess, **GraphProcess._launch_inputs(spec, {'x': 3}))
    assert node.is_finished_ok
    assert outputs['result'].value == 7
    assert set(node.base.links.get_outgoing(link_type=LinkType.CALL).all_link_labels()) == {
        'prepare_sum',
        'finish_sum',
    }


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:data-ports')
def test_orm_typed_inputs_arrive_as_nodes() -> None:
    outputs, node = run_get_node(ports.orm_passthrough, value=Int(4))
    assert node.is_finished_ok
    assert outputs['result'].value == 4


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('has_creator', [False, True], ids=['stored-directly', 'created-by-task'])
def test_task_can_return_a_loaded_node(has_creator: bool) -> None:
    """Returning a node found by UUID preserves its identity and creator."""
    if has_creator:
        original, creator = run_get_node(tasks.append_to_copy, values=orm.List([1]), value=2)
    else:
        original, creator = orm.List([1]).store(), None

    result, task = run_get_node(tasks.load_list, uuid=original.uuid)

    assert task.is_finished_ok
    assert result.uuid == original.uuid
    assert result.creator == creator
    link = task.base.links.get_outgoing(link_type=LinkType.RETURN).one()
    assert (link.link_label, link.node.uuid) == ('result', original.uuid)
    assert task.base.links.get_outgoing(link_type=LinkType.CREATE).all() == []


@pytest.mark.usefixtures('aiida_profile_clean')
def test_task_returns_a_node_it_explicitly_stored() -> None:
    """Storing a new node in the task body does not assign the task as its creator."""
    result, task = run_get_node(tasks.store_list)

    assert task.is_finished_ok
    assert result.creator is None
    link = task.base.links.get_outgoing(link_type=LinkType.RETURN).one()
    assert (link.link_label, link.node.uuid) == ('result', result.uuid)
    assert task.base.links.get_outgoing(link_type=LinkType.CREATE).all() == []


@pytest.mark.usefixtures('aiida_profile_clean')
def test_task_return_links_are_not_cached() -> None:
    from aiida.manage.caching import enable_caching

    first, second = orm.List([1]).store(), orm.List([1]).store()
    with enable_caching(identifier='*'):
        run_get_node(tasks.return_list, values=first)
        result, node = run_get_node(tasks.return_list, values=second)

    assert not node.base.caching.is_created_from_cache
    assert result.uuid == second.uuid


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:data-ports')
def test_task_can_publish_an_explicitly_edited_copy() -> None:
    original = orm.List([1])
    container = orm.DataList([original]).store()
    outputs, graph = run_get_node(task_graphs.append_to_returned_list, values=container)
    calls = graph.base.links.get_outgoing(link_type=LinkType.CALL).nested()
    passthrough, editor = calls['return_first_list'], calls['append_to_copy']

    assert passthrough.inputs.values.uuid == container.uuid
    assert passthrough.outputs.result.uuid == original.uuid
    link = passthrough.base.links.get_outgoing(link_type=LinkType.RETURN).one()
    assert (link.link_label, link.node.uuid) == ('result', original.uuid)
    assert passthrough.base.links.get_outgoing(link_type=LinkType.CREATE).all() == []
    assert original.creator is None

    result = outputs['result']
    assert editor.inputs.values.uuid == original.uuid
    assert original.get_list() == [1]
    assert result.uuid != original.uuid
    assert result.get_list() == [1, 2]
    assert result.creator.uuid == editor.uuid


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_on_wait_registers_each_pending_task_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Repeated wake-ups register one finish callback per pending task."""
    process = GraphProcess(inputs=call_programs.chain.get_launch_inputs(x=Int(2), y=3))
    [start] = process._run_state.step().starts
    process._run_state.started(start.key, 123)
    calls: list[int] = []
    monkeypatch.setattr(process.runner, 'call_on_process_finish', lambda pk, _callback: calls.append(pk))
    process._watch_pending()
    process._watch_pending()
    assert calls == [123]


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_load_waiting_checkpoint_rearms_child_callbacks(runner, monkeypatch: pytest.MonkeyPatch) -> None:
    """Restoring a checkpoint while tasks pend re-registers their finish callbacks."""
    from aiida.engine.processes.persistence import CheckpointPayload

    calls: list[int] = []
    monkeypatch.setattr(type(runner), 'call_on_process_finish', lambda self, pk, _cb: calls.append(pk))
    process = GraphProcess(inputs=call_programs.chain.get_launch_inputs(x=Int(2), y=3))
    [start] = process._run_state.step().starts
    process._run_state.started(start.key, 123)
    bundle = CheckpointPayload.from_object(process)
    process.close()
    calls.clear()
    restored = bundle.decode()
    assert calls == [123]
    assert restored._watched_pks == {123}
    restored.close()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_branch_condition_accepts_bool_nodes() -> None:
    """Branch conditions read `Bool` nodes by value like plain booleans."""
    outputs, node = run_get_node(branches.external_choice, value=2, condition=Bool(True))
    assert node.is_finished_ok
    assert outputs['result'].value == 3
    outputs, node = run_get_node(branches.external_choice, value=2, condition=Bool(False))
    assert node.is_finished_ok
    assert outputs['result'].value == 4


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_branch_condition_rejects_non_bool() -> None:
    """A branch condition of any other type fails loudly instead of coercing."""
    state = GraphRun(branches.external_choice.build()._require_template(), given={'value': 2, 'condition': Int(1)})
    with pytest.raises(GraphRuntimeError, match='must be a `bool` or `Bool`'):
        state.step()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(('flag', 'expected'), [(True, 12), (False, 3)], ids=['overwrite', 'keep'])
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_missing_else_keeps_prior_binding(flag: bool, expected: int) -> None:
    """Only the implicit else needs the previous binding."""
    state = GraphRun(branches.overwrite_if.build()._require_template(), given={'value': Int(2), 'flag': flag})
    assert [start.call_link_label for start in state.step().starts] == (
        ['add', 'branch_1__if__add'] if flag else ['add']
    )

    outputs, node = run_get_node(branches.overwrite_if, value=2, flag=flag)
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:bug-predicate-dispatch')
def test_loop_in_branch_runs() -> None:
    """A loop in one arm rebinds loop state per iteration."""
    outputs, node = run_get_node(branches.loop_in_branch, value=2, flag=True)
    assert node.is_finished_ok
    assert outputs['result'].value == 0
    outputs, node = run_get_node(branches.loop_in_branch, value=2, flag=False)
    assert node.is_finished_ok
    assert outputs['result'].value == -1


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:bug-predicate-dispatch')
def test_loop_in_missing_else_runs() -> None:
    """A loop in the only arm keeps the prior binding when skipped."""
    outputs, node = run_get_node(branches.loop_in_missing_else, value=2, flag=True)
    assert node.is_finished_ok
    assert outputs['result'].value == 0
    outputs, node = run_get_node(branches.loop_in_missing_else, value=2, flag=False)
    assert node.is_finished_ok
    assert outputs['result'].value == 3


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_overwrite_both_runs() -> None:
    """Both arms overwriting one name resolve to the taken side."""
    outputs, node = run_get_node(branches.overwrite_both, value=2, flag=True)
    assert node.is_finished_ok
    assert outputs['result'].value == 13
    outputs, node = run_get_node(branches.overwrite_both, value=2, flag=False)
    assert node.is_finished_ok
    assert outputs['result'].value == 103


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_alias_both_runs() -> None:
    """Both arms aliasing existing values resolve without tasks."""
    outputs, node = run_get_node(branches.alias_both, value=2, flag=True)
    assert node.is_finished_ok
    assert outputs['result'].value == 3
    outputs, node = run_get_node(branches.alias_both, value=2, flag=False)
    assert node.is_finished_ok
    assert outputs['result'].value == 4


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(('flag', 'expected'), [(True, 12), (False, 3)], ids=['call', 'alias'])
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_alias_call_runs(flag: bool, expected: int) -> None:
    """Only the alias arm waits for the upstream result; both arms expose the same output."""
    state = GraphRun(branches.alias_call.build()._require_template(), given={'condition': Int(2), 'flag': flag})
    assert [start.call_link_label for start in state.step().starts] == (
        ['add', 'branch_1__if__add'] if flag else ['add']
    )

    outputs, node = run_get_node(branches.alias_call, condition=2, flag=flag)
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_alias_input_runs() -> None:
    """An alias to a graph input merges under the task port."""
    outputs, node = run_get_node(branches.alias_input, value=2, other=10, flag=True)
    assert node.is_finished_ok
    assert outputs['result'].value == 3
    outputs, node = run_get_node(branches.alias_input, value=2, other=10, flag=False)
    assert node.is_finished_ok
    assert outputs['result'].value == 10


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_alias_inputs_runs() -> None:
    """Two same-type input aliases merge under the first port."""
    outputs, node = run_get_node(branches.alias_inputs, value=2, other=10, flag=True)
    assert node.is_finished_ok
    assert outputs['result'].value == 2
    outputs, node = run_get_node(branches.alias_inputs, value=2, other=10, flag=False)
    assert node.is_finished_ok
    assert outputs['result'].value == 10


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'nullable',
    [
        pytest.param(3, id='value'),
        pytest.param(
            None,
            id='none',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
    ],
)
@pytest.mark.xfail(strict=True, reason='parity:data-ports')
def test_namespace_return_runs(nullable: int | None) -> None:
    """A whole input namespace returns its existing nodes without creating data."""
    config = {'settings': {'count': 5, 'nullable': nullable}, 'label': 'ab'}
    outputs, node = run_get_node(ports.namespace_return, config=config)
    assert node.is_finished_ok
    assert outputs['result']['settings']['count'].value == 5
    if nullable is None:
        assert 'nullable' not in outputs['result']['settings']
    else:
        assert outputs['result']['settings']['nullable'].value == 3
    assert outputs['result']['label'].value == 'ab'
    assert node.base.links.get_outgoing(link_type=LinkType.CREATE).all() == []
    assert outputs['result']['settings']['count'].uuid == node.inputs.graph_inputs__config__settings__count.uuid


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:structured-outputs')
def test_nested_outputs_run() -> None:
    """A nested dict return groups one task output without creating data."""
    outputs, node = run_get_node(ports.nested_outputs, x=2)
    assert node.is_finished_ok
    assert outputs['outer']['inner'].value == 3
    assert node.base.links.get_outgoing(link_type=LinkType.CREATE).all() == []


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:output-access')
def test_return_pair_runs() -> None:
    """A whole task-outputs namespace returns the task's own nodes."""
    outputs, node = run_get_node(ports.return_pair, x=2, y=3)
    assert node.is_finished_ok
    assert outputs['result']['sum'].value == 5
    assert outputs['result']['product'].value == 6
    assert node.base.links.get_outgoing(link_type=LinkType.CREATE).all() == []
    (child,) = node.called
    assert outputs['result']['sum'].uuid == child.outputs.sum.uuid
    assert outputs['result']['product'].uuid == child.outputs.product.uuid


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:data-ports')
def test_forward_namespace_omits_absent_field() -> None:
    """A returned namespace leaves out an optional field the caller omitted."""
    outputs, node = run_get_node(workchains.forward_optional_namespace, bundle={'x': 1})
    assert node.is_finished_ok
    assert {name: value.value for name, value in outputs['result'].items()} == {'x': 1}


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration',
    [pytest.param(branches.alias_namespace_mixed, id='mixed'), pytest.param(branches.alias_namespace_both, id='both')],
)
@pytest.mark.parametrize('flag', [pytest.param(True, id='true'), pytest.param(False, id='false')])
@pytest.mark.xfail(strict=True, reason='parity:data-ports')
def test_namespace_alias_arms_run(declaration: GraphHandle, flag: bool) -> None:
    """Whole-namespace alias arms return the taken side's existing nodes."""
    outputs, node = run_get_node(declaration, value=2, flag=flag)
    assert node.is_finished_ok
    expected = {'sum': 5, 'product': 6} if flag else {'sum': 6, 'product': 8}
    assert {name: value.value for name, value in outputs['result'].items()} == expected
    assert node.base.links.get_outgoing(link_type=LinkType.CREATE).all() == []


def test_trailing_underscore_task_name_rejected() -> None:
    """A task class name must be a valid link label."""
    from aiida.engine.processes.calcjobs.calcjob import CalcJob

    class Trailing_(CalcJob):  # noqa: N801 - the test needs an invalid link label
        pass

    with pytest.raises(GraphTypeCheckError, match='invalid as a link label'):
        task(Trailing_)


def test_trailing_underscore_function_name_rejected() -> None:
    """A task function name must be a valid link label."""
    namespace: dict[str, t.Any] = {}
    exec('def trailing_(): ...', namespace)

    with pytest.raises(GraphLanguageError, match='invalid as a link label'):
        task(namespace['trailing_'])


def test_forward_string_exclusion_accepted() -> None:
    """A single string exclusion drops one port."""
    assert Forward(tasks.add, exclude='y').exclude == ('y',)


def test_forward_invalid_marker_rejected() -> None:
    """A forward exclusion must name input paths."""
    with pytest.raises(GraphLanguageError, match='must be strings'):
        Forward(tasks.add, exclude=(42,))


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_loop_condition_rejects_non_bool() -> None:
    """A loop condition of any other type fails loudly instead of coercing."""
    state = GraphRun(loops.countdown.build()._require_template(), given={'value': 3, 'condition': Int(1)})
    with pytest.raises(GraphRuntimeError, match='must be a `bool` or `Bool`'):
        state.step()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:bug-predicate-dispatch')
def test_branch_in_loop_runs() -> None:
    """A branch inside a loop body rebinds loop state per iteration."""
    outputs, node = run_get_node(loops.nested_branch_in_loop, value=2)
    assert node.is_finished_ok
    assert outputs['result'].value == -1


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:bug-predicate-dispatch')
def test_nested_branch_updates_loop_check() -> None:
    """A loop check updated only inside nested branches still ends the loop."""
    outputs, node = run_get_node(loops.nested_condition_update, value=3, running=True)
    assert node.is_finished_ok
    assert outputs['result'].value == -1


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:bug-predicate-dispatch')
def test_nested_loops_run() -> None:
    """A loop inside a loop body threads inner state through the region."""
    outputs, node = run_get_node(loops.nested_loops, value=2)
    assert node.is_finished_ok
    assert outputs['result'].value == -1


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'rounds',
    [
        pytest.param(0, id='never'),
        pytest.param(
            1,
            id='once',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            2,
            id='twice',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
    ],
)
@pytest.mark.xfail(strict=True, reason='parity:data-ports')
def test_loop_pair_sum_runs(rounds: int) -> None:
    """A namespace rebound across iterations carries fresh state into each pass."""
    outputs, node = run_get_node(loops.loop_pair_sum, value=2, rounds=rounds)
    assert node.is_finished_ok
    assert outputs['result'].value == 2 + rounds
    assert node.base.links.get_outgoing(link_type=LinkType.CREATE).all() == []


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'rounds',
    [
        pytest.param(0, id='never'),
        pytest.param(
            1,
            id='once',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            2,
            id='twice',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
    ],
)
@pytest.mark.xfail(strict=True, reason='parity:data-ports')
def test_loop_into_dynamic_input_runs(rounds: int) -> None:
    """A loop-carried namespace feeds an optional dynamic process input."""
    outputs, node = run_get_node(workchains.loop_into_dynamic_input, text=Dict({'text': 'hello'}), rounds=rounds)
    assert node.is_finished_ok
    assert outputs['result'].value == {'text': 'hello'}


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'flag',
    [
        pytest.param(True, id='true'),
        pytest.param(
            False,
            id='false',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
    ],
)
@pytest.mark.xfail(strict=True, reason='parity:data-ports')
def test_call_namespace_arms_run(flag: bool) -> None:
    """A field selected after namespace graph calls on both arms reads the branch root."""
    outputs, node = run_get_node(branches.call_namespace_both, value=2, flag=flag)
    assert node.is_finished_ok
    assert outputs['result'].value == (5 if flag else 6)
    assert node.base.links.get_outgoing(link_type=LinkType.CREATE).all() == []


@pytest.mark.usefixtures('aiida_profile_clean')
def test_task_can_run_without_retrievable_source(monkeypatch: pytest.MonkeyPatch) -> None:
    namespace = {'__name__': tasks.__name__}
    exec(compile('def generated(value: int) -> int:\n    return value + 1\n', '<generated-task>', 'exec'), namespace)
    declaration = task(namespace['generated'])
    monkeypatch.setattr(tasks, 'generated', declaration, raising=False)
    result, node = run_get_node(declaration, value=3)
    assert node.is_finished_ok
    assert result.value == 4


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_zero_iteration_loop_returns_initial_state() -> None:
    """A never-entered loop returns its initial state like the equivalent Python loop."""
    value = Int(3).store()
    outputs, node = run_get_node(loops.countdown, value=value, condition=False)
    assert node.is_finished_ok
    assert outputs['result'].uuid == value.uuid
    assert not node.called


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_downstream_task_consumes_zero_iteration_loop_output() -> None:
    """A task consuming a never-entered loop's output reads its passed-through state."""
    outputs, node = run_get_node(loops.countdown_then_add, value=3, condition=False)
    assert node.is_finished_ok
    assert outputs['result'].value == 4


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_downstream_task_consumes_loop_output() -> None:
    """A task consuming a finished loop's output reads the last iteration's state."""
    outputs, node = run_get_node(loops.countdown_then_add, value=3, condition=True)
    assert node.is_finished_ok
    assert outputs['result'].value == 1


def _calls(node: ProcessNode) -> dict[str, ProcessNode]:
    """Return the processes a graph called, keyed by call link label."""
    return {link.link_label: link.node for link in node.base.links.get_outgoing(link_type=LinkType.CALL).all()}


@pytest.mark.xfail(strict=True, reason='parity:calcjob-task')
@pytest.mark.usefixtures('aiida_profile_clean')
def test_loop_body_calls_launch_from_graph(aiida_code_installed) -> None:
    """Every call site kind in a loop body launches from the graph itself, once per iteration.

    A nested graph stays a child graph; all its iterations share one stored declaration.
    """
    code = aiida_code_installed(default_calc_job_plugin='core.arithmetic.add', filepath_executable='/bin/bash')
    outputs, node = run_get_node(calcjobs.calls_in_loop, value=1, rounds=2, code=code)
    assert node.is_finished_ok
    assert outputs['result'].value == 3
    calls = _calls(node)
    body = {
        'add_calc': 'CalcJobNode',
        'add_chain': 'WorkChainNode',
        'chain': 'GraphNode',
        'decrement': 'TaskNode',
        'is_positive': 'TaskNode',
    }
    assert {label: type(child).__name__ for label, child in calls.items()} == {
        'add': 'TaskNode',
        'add_calc': 'CalcJobNode',
        'loop_4_initial__is_positive': 'TaskNode',
        **{f'loop_4_iteration_{index}__{name}': kind for index in range(2) for name, kind in body.items()},
    }
    assert all(child.is_finished_ok for child in calls.values())
    assert [calls[f'loop_4_iteration_{index}__chain'].outputs.result.value for index in range(2)] == [2, 3]
    declarations = {
        calls[f'loop_4_iteration_{index}__chain'].base.links.get_incoming().get_node_by_label('graph').pk
        for index in range(2)
    }
    assert len(declarations) == 1


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'cap, match',
    [
        pytest.param(0, 'allowing at least one iteration', id='zero-cap'),
        pytest.param(
            2.5,
            'needs an integer',
            id='non-integer-cap',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
    ],
)
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_loop_max_iterations_validated(cap: t.Any, match: str) -> None:
    """An unusable loop cap fails naming the violated rule."""
    import dataclasses

    from aiida.engine.processes.graphs.ir import LoopControl

    spec = loops.countdown.build()._require_template()
    loop = spec.steps[0]
    assert isinstance(loop, LoopControl)
    patched = [dataclasses.replace(loop, max_iterations=cap) if step is loop else step for step in spec.steps]
    with pytest.raises(GraphTypeCheckError, match=match):
        dataclasses.replace(spec, steps=tuple(patched))


def _capped_countdown(cap: int) -> GraphIR:
    """Return the `countdown` graph with its loop capped at `cap` iterations."""
    import dataclasses

    from aiida.engine.processes.graphs.ir import LoopControl

    spec = loops.countdown.build()._require_template()
    loop = spec.steps[0]
    assert isinstance(loop, LoopControl)
    return dataclasses.replace(spec, steps=(dataclasses.replace(loop, max_iterations=cap),))


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_loop_raises_after_max_iterations() -> None:
    """A loop needing more iterations than its cap runs exactly `max_iterations` iterations, then raises."""
    process = GraphProcess(inputs=GraphProcess._launch_inputs(_capped_countdown(2), {'value': 3, 'condition': True}))
    try:
        # With `>` instead of `>=` the cap would admit a third iteration and the graph would finish.
        with pytest.raises(GraphMaxIterationsError, match='loop `loop_1` exceeded 2 iterations'):
            process.execute()
        assert process.node.is_excepted
        assert sorted(_calls(process.node)) == [
            f'loop_1_iteration_{index}__{name}' for index in range(2) for name in ('decrement', 'is_positive')
        ]
    finally:
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_loop_finishing_at_max_iterations_succeeds() -> None:
    """A loop whose condition clears in its last allowed iteration finishes; the cap is not an early trigger."""
    inputs = GraphProcess._launch_inputs(_capped_countdown(3), {'value': 3, 'condition': True})
    outputs, node = run_get_node(GraphProcess, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == 0


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_failed_loop_iteration_dispatches_no_next_iteration(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed body task fails the loop without dispatching further, naming the task behind its iteration."""
    import aiida.engine.processes.graphs.run as run_module

    state = GraphRun(loops.countdown.build()._require_template(), given={'value': 3, 'condition': True})
    [start] = state.step().starts
    assert start.call_link_label == 'loop_1_iteration_0__decrement'

    class _Failed:
        is_finished_ok = False

    monkeypatch.setattr(run_module, 'load_node', lambda _pk: _Failed())
    state.completed(start.key, 111)
    assert state.step().starts == []
    assert state.failed == [state.graph.step('loop_1').id]
    failure = state.first_failure()
    assert failure is not None
    run, failed = failure
    assert run.call_link_label(failed) == 'loop_1_iteration_0__decrement'


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_failed_body_task_names_its_call_site() -> None:
    """A task failing inside a loop body fails the graph with the task's call-link label."""
    _, node = run_get_node(loops.failing_body, value=3, condition=True)
    assert node.exit_status == GraphProcess.exit_codes.ERROR_TASK_FAILED.status
    assert node.exit_message == 'The step `loop_1_iteration_0__fail_always` did not finish successfully.'
    assert {label: child.is_excepted for label, child in _calls(node).items()} == {
        'loop_1_iteration_0__fail_always': True
    }


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:bind')
def test_task_alias_can_match_loop_iteration_label() -> None:
    """The task still runs and produces its own result after a loop body task with the same label."""
    outputs, node = run_get_node(loops.countdown_with_iteration_alias, value=2, condition=True)
    assert node.is_finished_ok
    assert outputs['result'].value == 1
    calls = node.base.links.get_outgoing(
        link_type=LinkType.CALL, link_label_filter='loop_1_iteration_0__decrement'
    ).all()
    assert len(calls) == 2
    assert len({call.node.pk for call in calls}) == 2


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_nested_graph_has_child_workflow_provenance() -> None:
    """A nested declaration executes as a child graph with its own task calls."""
    outputs, node = run_get_node(call_programs.nested_multiply_add, x=2, y=3, z=4)
    assert node.is_finished_ok
    assert outputs['result'].value == 11
    calls: dict[str, ProcessNode] = node.base.links.get_outgoing(link_type=LinkType.CALL).nested()
    assert set(calls) == {'add', 'multiply_add'}
    child = calls['multiply_add']
    assert isinstance(child, GraphNode)
    assert child.process_label == 'tests.engine.processes.graphs.programs.calls:multiply_add'
    assert child.is_finished_ok
    assert child.outputs.result.value == 10
    assert child.is_sealed
    assert child.inputs.graph_inputs.x.uuid == node.inputs.graph_inputs.x.uuid
    assert child.inputs.graph.get_dict()['identifier'] == child.process_label
    assert calls['add'].inputs.x.uuid == child.outputs.result.uuid
    children: dict[str, ProcessNode] = child.base.links.get_outgoing(link_type=LinkType.CALL).nested()
    assert set(children) == {'multiply', 'add'}


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(('condition', 'expected'), [(True, 3), (False, 4)], ids=['body', 'otherwise'])
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_branch_arm_tasks_are_called_by_graph(condition: bool, expected: int) -> None:
    """The taken arm's task is called by the graph under the branch address; no child graph runs."""
    _, node = run_get_node(branches.external_choice, value=2, condition=condition)
    assert node.is_finished_ok
    arm = 'if' if condition else 'else'
    assert {label: (type(child).__name__, child.outputs.result.value) for label, child in _calls(node).items()} == {
        f'branch_1__{arm}__add': ('TaskNode', expected)
    }


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('first', 'second', 'label', 'expected'),
    [
        pytest.param(True, False, 'branch_1__if__add', 3, id='if'),
        pytest.param(
            False,
            True,
            'branch_1__else__branch_1__if__add',
            4,
            id='elif',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            False,
            False,
            'branch_1__else__branch_1__else__add',
            5,
            id='else',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
    ],
)
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_elif_arm_call_labels(first: bool, second: bool, label: str, expected: int) -> None:
    outputs, node = run_get_node(branches.elif_choice, value=2, first=first, second=second)
    assert outputs['result'].value == expected
    assert {name: child.outputs.result.value for name, child in _calls(node).items()} == {label: expected}


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('outer', 'inner', 'label', 'expected'),
    [
        pytest.param(True, True, 'branch_1__if__branch_1__if__add', 3, id='nested-if'),
        pytest.param(
            True,
            False,
            'branch_1__if__branch_1__else__add',
            4,
            id='nested-else',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            False,
            False,
            'branch_1__else__add',
            5,
            id='outer-else',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
    ],
)
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_nested_branch_arm_call_labels(outer: bool, inner: bool, label: str, expected: int) -> None:
    outputs, node = run_get_node(branches.nested_choice, value=2, outer=outer, inner=inner)
    assert outputs['result'].value == expected
    assert {name: child.outputs.result.value for name, child in _calls(node).items()} == {label: expected}


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_loop_iteration_tasks_are_called_by_graph() -> None:
    """Each iteration's tasks are called by the graph under the iteration address; no child graph runs."""
    _, node = run_get_node(loops.countdown, value=2, condition=True)
    assert node.is_finished_ok
    assert {label: (type(child).__name__, child.outputs.result.value) for label, child in _calls(node).items()} == {
        'loop_1_iteration_0__decrement': ('TaskNode', 1),
        'loop_1_iteration_0__is_positive': ('TaskNode', True),
        'loop_1_iteration_1__decrement': ('TaskNode', 0),
        'loop_1_iteration_1__is_positive': ('TaskNode', False),
    }


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('value', 'labels'),
    [
        pytest.param(0, ['loop_2_initial__is_positive'], id='zero-iterations'),
        pytest.param(
            2,
            [
                'loop_2_initial__is_positive',
                'loop_2_iteration_0__decrement',
                'loop_2_iteration_0__is_positive',
                'loop_2_iteration_1__decrement',
                'loop_2_iteration_1__is_positive',
            ],
            id='two-iterations',
            marks=pytest.mark.xfail(strict=True, reason='parity:bug-predicate-dispatch'),
        ),
    ],
)
@pytest.mark.xfail(strict=True, reason='parity:bug-predicate-dispatch')
def test_direct_loop_condition_names_initial_check(value: int, labels: list[str]) -> None:
    outputs, node = run_get_node(loops.countdown_call, value=value)
    assert outputs['result'].value == 0
    assert set(_calls(node)) == set(labels)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:bug-predicate-dispatch')
def test_explicit_loop_condition_alias_is_unchanged() -> None:
    outputs, node = run_get_node(loops.countdown_call_with_alias, value=0)
    assert outputs['result'].value == 0
    assert set(_calls(node)) == {'start_check'}


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:bug-predicate-dispatch')
def test_nested_body_addresses_compose() -> None:
    """A loop inside a branch inside a loop labels its tasks with every enclosing body address."""
    outputs, node = run_get_node(loops.loop_in_branch_in_loop, value=2)
    assert node.is_finished_ok
    assert outputs['result'].value == -1
    inner = 'loop_2_iteration_0__branch_1__if__loop_2'
    assert {label: child.outputs.result.value for label, child in _calls(node).items()} == {
        'loop_2_initial__is_positive': True,
        'loop_2_iteration_0__is_positive': True,
        'loop_2_iteration_0__branch_1__if__loop_2_initial__is_positive': True,
        f'{inner}_iteration_0__decrement': 1,
        f'{inner}_iteration_0__is_positive': True,
        f'{inner}_iteration_1__decrement': 0,
        f'{inner}_iteration_1__is_positive': False,
        'loop_2_iteration_0__decrement': -1,
        'loop_2_iteration_0__is_positive_2': False,
    }


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_identifierless_top_level_falls_back_to_class_name() -> None:
    """A parentless graph without identifier keeps the default process label."""
    import dataclasses

    spec = dataclasses.replace(call_programs.chain.build()._require_template(), identifier=None)
    _, node = run_get_node(GraphProcess, **GraphProcess._launch_inputs(spec, {'x': 2, 'y': 3}))
    assert node.is_finished_ok
    assert node.process_label == 'GraphProcess'


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_multiply_add_preserves_named_outputs_and_original_input() -> None:
    """The arithmetic graph retains input identity and returns the addition output."""
    original: Int = Int(2)
    outputs, node = run_get_node(call_programs.multiply_add, x=original, y=3, z=4)
    assert node.is_finished_ok
    assert set(outputs) == {'result'}
    assert outputs['result'].value == 10
    calls: dict[str, ProcessNode] = node.base.links.get_outgoing(link_type=LinkType.CALL).nested()
    assert set(calls) == {'multiply', 'add'}
    assert node.inputs.graph_inputs.x.uuid == original.uuid
    assert calls['multiply'].inputs.x.uuid == original.uuid
    assert calls['multiply'].caller == node
    assert set(node.called) == set(calls.values())
    assert node.base.links.get_outgoing(link_type=(LinkType.CALL_CALC, LinkType.CALL_WORK)).all() == []
    assert {link.link_type for link in node.base.links.get_incoming()} == {LinkType.INPUT}
    assert {link.link_type for link in calls['multiply'].base.links.get_incoming()} == {LinkType.INPUT, LinkType.CALL}
    assert {link.link_type for link in node.base.links.get_outgoing()} == {LinkType.CALL, LinkType.RETURN}
    assert {link.link_type for link in calls['multiply'].base.links.get_outgoing()} == {LinkType.CREATE}
    assert calls['multiply'].outputs.result.value == 6
    assert calls['add'].inputs.x.uuid == calls['multiply'].outputs.result.uuid
    assert outputs['result'].uuid == calls['add'].outputs.result.uuid


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_chain_has_no_created_outputs() -> None:
    """Graphs return existing nodes instead of creating data."""
    outputs, node = run_get_node(call_programs.chain, x=2, y=3)
    assert node.is_finished_ok
    assert outputs['result'].value == 8
    assert node.base.links.get_outgoing(link_type=LinkType.CREATE).all() == []


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:data-ports')
def test_dictionary_leaf_is_a_single_node() -> None:
    """Dictionary leaves store as one node shared by caller and task."""
    outputs, node = run_get_node(ports.dictionary_input, values={'answer': 42})
    assert outputs['result'].value == 42
    linked = node.base.links.get_incoming(link_type=LinkType.INPUT).get_node_by_label('graph_inputs__values')
    assert isinstance(linked, Dict)
    child = node.called[0]
    assert child.inputs.values.uuid == linked.uuid


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:data-ports')
def test_input_reference_feeds_alias_and_computed_collection() -> None:
    """One root input keeps its stored alias and its native expression member type."""
    value = Int(2).store()
    outputs, node = run_get_node(ports.alias_and_computed, value=value)
    assert node.is_finished_ok
    assert outputs['alias'].uuid == value.uuid
    assert outputs['computed'].value == 2


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:data-ports')
def test_missing_inputs_are_aggregated() -> None:
    with pytest.raises(MissingRequiredInputsError) as caught:
        ports.whole.get_launch_inputs(config={'settings': {}})
    assert 'config.settings.nullable' in str(caught.value)
    with pytest.raises(MissingRequiredInputsError, match='missing required graph inputs'):
        call_programs.chain.get_launch_inputs()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_dynamic_leaf_stores_as_node() -> None:
    """A dynamic extra leaf arrives in provenance as a node."""
    _outputs, node = run_get_node(ports.input_passthrough, value=4)
    assert node.is_finished_ok
    linked = node.base.links.get_incoming(link_type=LinkType.INPUT).get_node_by_label('graph_inputs__value')
    assert isinstance(linked, Int)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_unexpected_inputs_are_rejected() -> None:
    with pytest.raises(TypeError, match='unexpected keyword argument'):
        call_programs.chain.get_launch_inputs(x=1, y=2, surprise=3)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_task_failure_does_not_dispatch_downstream() -> None:
    outputs, node = run_get_node(call_programs.failed, x=2)
    assert node.exit_status == 400
    assert outputs == {}
    assert len(node.called) == 1


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_raw_graph_launch_uses_fixed_boundary_contract() -> None:
    outputs, node = run_get_node(
        GraphProcess,
        graph=Dict(dict=call_programs.chain.build()._require_template().to_dict()),
        graph_inputs={'x': 2, 'y': 3},
    )
    assert node.is_finished_ok
    assert outputs['result'].value == 8
    assert isinstance(node, GraphNode)
    with pytest.raises(MissingRequiredInputsError, match='missing required graph inputs'):
        GraphProcess(
            inputs={
                'graph': Dict(dict=call_programs.chain.build()._require_template().to_dict()),
                'graph_inputs': {'x': 2},
            }
        )


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_checkpoint_preserves_boundary_node_and_runtime_values() -> None:
    from aiida.engine.persistence import AiidaCheckpointPersister

    original = Int(2)
    process = GraphProcess(inputs=call_programs.chain.get_launch_inputs(x=original, y=3))
    restored = None
    try:
        assert process.inputs.graph_inputs.x == 2
        persister = AiidaCheckpointPersister()
        persister.save_checkpoint(process)
        process.close()
        restored = persister.load_checkpoint(process.pid).decode()
        assert isinstance(restored, GraphProcess)
        assert restored.inputs.graph_inputs.x == 2
        assert restored._run_state.given['x'].uuid == original.uuid
        assert restored._run_state.to_dict() == process._run_state.to_dict()
        restored.execute()
        assert restored.node.is_finished_ok
        assert restored.outputs['result'].value == 8
    finally:
        if restored is not None:
            restored.close()
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_checkpointed_scheduler_does_not_repeat_completed_tasks() -> None:
    state = GraphRun(call_programs.chain.build()._require_template(), given={'x': Int(2), 'y': Int(3)})
    [start] = state.step().starts
    assert start.call_link_label == 'add'
    _, completed = tasks.add.run_get_node(x=2, y=3)
    assert completed.pk is not None
    state.started(start.key, completed.pk)
    state.completed(start.key, completed.pk)
    restored = GraphRun.from_dict(state.graph, state.given, state.to_dict())
    assert [start.call_link_label for start in restored.step().starts] == ['add_2']


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_run_state_versions_its_checkpoints() -> None:
    """Scheduler checkpoints require the current version."""
    from aiida.engine.processes.graphs.run import _STATE_VERSION

    state = GraphRun(call_programs.chain.build()._require_template(), given={'x': Int(2), 'y': Int(3)})
    assert state.to_dict().get('version') == _STATE_VERSION
    saved = state.to_dict()
    without_version = {key: value for key, value in saved.items() if key != 'version'}
    for invalid in (without_version, {**saved, 'version': '0.0'}):
        with pytest.raises(GraphTypeCheckError, match='cannot read a graph run declaration'):
            GraphRun.from_dict(state.graph, state.given, invalid)


def test_task_node_archive_round_trip(aiida_profile_clean, tmp_path) -> None:
    """Task nodes retain their type and both kinds of output links in an archive."""
    from aiida.orm.nodes.data.container import is_owned
    from aiida.tools.archive import create_archive, import_archive

    result, node = run_get_node(tasks.add, x=2, y=3)
    container = orm.DataList([orm.List([1])]).store()
    returned, passthrough = run_get_node(tasks.return_first_list, values=container)
    assert {task.uuid for task in orm.QueryBuilder().append(orm.TaskNode).all(flat=True)} == {
        node.uuid,
        passthrough.uuid,
    }
    assert orm.QueryBuilder().append(orm.CalcFunctionNode).count() == 0

    task_uuid, result_uuid = node.uuid, result.uuid
    passthrough_uuid, returned_uuid = passthrough.uuid, returned.uuid
    path = tmp_path / 'task.aiida'
    create_archive([node, passthrough], filename=path)
    aiida_profile_clean.reset_storage()
    import_archive(path)

    restored = orm.load_node(task_uuid)
    assert isinstance(restored, orm.TaskNode)
    assert restored.outputs.result.uuid == result_uuid
    assert restored.outputs.result.creator.uuid == task_uuid

    restored = orm.load_node(passthrough_uuid)
    assert isinstance(restored, orm.TaskNode)
    assert restored.outputs.result.uuid == restored.inputs.values[0].uuid == returned_uuid
    assert is_owned(restored.outputs.result)
    assert restored.base.links.get_outgoing(link_type=LinkType.RETURN).one().node.uuid == returned_uuid


@pytest.mark.usefixtures('aiida_profile_clean')
def test_task_container_member_dependencies_use_input_links() -> None:
    """Member dependencies are traversable without appearing as named input ports."""
    member = Int(2)
    values = orm.DataList([member]).store()
    task_node = orm.TaskNode()
    task_node.base.links.add_incoming(values, LinkType.INPUT, 'values')
    task_node.store()

    assert set(task_node.inputs) == {'values'}
    inputs = task_node.base.links.get_incoming(link_type=LinkType.INPUT)
    assert {node.pk for node in inputs.all_nodes()} == {values.pk, member.pk}
    descendants = (
        orm.QueryBuilder()
        .append(orm.Int, filters={'id': member.pk}, tag='member')
        .append(orm.TaskNode, with_ancestors='member', project='id')
        .all(flat=True)
    )
    assert descendants == [task_node.pk]


@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_graph_link_archive_round_trip(aiida_profile_clean, tmp_path) -> None:
    """Exporting a graph follows its INPUT and CALL links and restores their types."""
    from aiida.tools.archive import create_archive, import_archive

    original = Int(2)
    outputs, graph = run_get_node(call_programs.multiply_add, x=original, y=3, z=4)
    graph_uuid, input_uuid, output_uuid = graph.uuid, original.uuid, outputs['result'].uuid
    path = tmp_path / 'graph.aiida'
    create_archive([graph], filename=path)
    aiida_profile_clean.reset_storage()
    import_archive(path)

    restored = orm.load_node(graph_uuid)
    assert isinstance(restored, GraphNode)
    assert restored.inputs.graph_inputs.x.uuid == input_uuid
    assert restored.outputs.result.uuid == output_uuid
    calls = restored.base.links.get_outgoing(link_type=LinkType.CALL).nested()
    assert set(calls) == {'add', 'multiply'}
    assert all(task_node.caller == restored for task_node in calls.values())
    assert calls['multiply'].inputs.x.uuid == input_uuid
    assert restored.outputs.result.creator == calls['add']


def test_task_handle_call_raises() -> None:
    """A task handle declares work; a direct call raises and points at `run` and `run_get_node`."""
    with pytest.raises(GraphError, match='declares a task'):
        tasks.add(x=1, y=2)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_tasks_are_cached() -> None:
    from aiida.manage.caching import enable_caching

    with enable_caching(identifier='*'):
        _, first = run_get_node(call_programs.chain, x=11, y=2)
        outputs, again = run_get_node(call_programs.chain, x=11, y=2)
    assert first.is_finished_ok and again.is_finished_ok
    assert outputs['result'].value == 15
    assert all(not child.base.caching.is_created_from_cache for child in first.called)
    assert all(child.base.caching.is_created_from_cache for child in again.called)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'function',
    [
        pytest.param(tasks.mistyped_list, id='list'),
        pytest.param(tasks.mistyped_dict, id='dict'),
    ],
)
def test_parameterized_output_annotation_rejects_other_container(function: FunctionTaskHandle[t.Any, t.Any]) -> None:
    with pytest.raises(ValueError, match='not of the right type'):
        run_get_node(function, x=3)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_invalid_output_is_rejected_at_runtime() -> None:
    with pytest.raises(ValueError, match='not of the right type'):
        run_get_node(tasks.mistyped_output, x=1)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_task_body_runs_plain_python() -> None:
    """Task bodies execute with imports, loops, and comprehensions; only graph bodies lower."""
    outputs, node = run_get_node(tasks.statistics, values=[2.0, 4.0, 4.0, 4.0, 5.0, 5.0, 7.0, 9.0])
    assert node.is_finished_ok
    assert outputs['mean'].value == 5.0
    assert outputs['stdev'].value == 2.0


@pytest.mark.usefixtures('aiida_profile_clean')
def test_single_field_model_uses_named_output() -> None:
    """A single-field model stores its value under the field name, not `result`."""
    outputs, node = run_get_node(tasks.mismatched_alpha, value=2)
    assert node.is_finished_ok
    assert isinstance(outputs['alpha'], Int)
    assert outputs['alpha'].value == 2


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, match',
    [
        pytest.param(tasks.scalar_for_named, {}, 'returned a single value', id='scalar-return'),
        pytest.param(tasks.extra_outputs, {'value': 2}, 'returned undeclared outputs', id='extra-outputs'),
        pytest.param(tasks.empty_outputs, {'value': 2}, 'omitted required outputs', id='empty-mapping'),
    ],
)
def test_named_task_output_mismatches_fail(declaration: t.Any, inputs: dict[str, t.Any], match: str) -> None:
    """A task returning other than its declared outputs fails naming the mismatch."""
    with pytest.raises(GraphValidationError, match=match):
        run_get_node(declaration, **inputs)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, match',
    [
        pytest.param(tasks.pair_outputs, 'instead of a tuple', id='tuple-outputs'),
        pytest.param(tasks.bare_tuple_outputs, 'instead of a tuple', id='bare-tuple-outputs'),
    ],
)
def test_output_declarations_rejected(declaration: t.Any, match: str) -> None:
    """Use a model rather than a tuple for multiple outputs."""
    with pytest.raises(GraphTypeCheckError, match=match):
        task(declaration)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_typevar_inputs_expanded() -> None:
    """A constrained type variable declares the union of its constraints."""
    from aiida.engine.processes.graphs.port_declarations import declaration_for_annotation

    declaration = declaration_for_annotation(t.TypeVar('T', int, float))
    assert getattr(declaration, 'types', None) == (int, float)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_typevar_output_expanded() -> None:
    """A constrained type variable declares a union output port."""
    from aiida.engine.processes.graphs.tasks import _declare_output_ports
    from aiida.engine.processes.process_spec import ProcessSpec

    spec = ProcessSpec()
    _declare_output_ports(t.TypeVar('T', int, float), spec)
    assert spec.outputs['result'].valid_type == (Int, Float)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_nested_typevar_rejected() -> None:
    """A type variable inside a generic annotation is rejected."""
    from aiida.engine.processes.graphs.port_declarations import declaration_for_annotation

    with pytest.raises(GraphTypeCheckError, match='not nested generics'):
        declaration_for_annotation(list[t.TypeVar('T')])


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:data-ports')
def test_optional_task_output_value_arm_runs() -> None:
    """An optional task output returning a value executes normally."""
    outputs, node = run_get_node(call_programs.optional_result, x=2, flag=True)
    assert node.is_finished_ok
    assert outputs['result'].value == 3


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:data-ports')
def test_optional_task_output_none_arm_rejected() -> None:
    """A task returning `None` for a declared output fails like any missing output."""
    outputs, node = run_get_node(call_programs.optional_result, x=2, flag=False)
    assert node.exit_status == 400
    assert outputs == {}
    assert node.called[0].exit_status == 11


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:data-ports')
def test_omitted_defaulted_namespace_fills() -> None:
    """Omitting a required namespace whose children all default still launches."""
    launch = ports.selected_field.get_launch_inputs()
    assert launch['graph_inputs'] == {'settings': {'count': 2}}


@pytest.mark.usefixtures('aiida_profile_clean')
def test_task_process_checkpoint_round_trips() -> None:
    """A task process saves and restores its spec and inputs."""
    from aiida.engine.processes.persistence import CheckpointPayload
    from tests.engine.processes.graphs.programs import tasks

    process = tasks.add.process_class(inputs=tasks.add.get_launch_inputs(x=2, y=3))
    payload = CheckpointPayload.from_object(process)
    process.close()
    restored = payload.decode()
    assert type(restored) is type(process)
    assert sorted(restored.spec().outputs) == ['result']
    assert restored.inputs['x'] == 2


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:calcjob-task')
def test_calcjob_task_runs_straight_line_graph(aiida_code_installed) -> None:
    """A `CalcJob` task wires non-metadata inputs and returns the parsed sum."""
    code = aiida_code_installed(default_calc_job_plugin='core.arithmetic.add', filepath_executable='/bin/bash')
    outputs, node = run_get_node(
        calcjobs.add_single,
        x=2,
        y=3,
        code=code,
        runtime_config={'add_calc': {'metadata': {'options': {'custom_scheduler_commands': '# sentinel'}}}},
    )
    assert node.is_finished_ok
    assert outputs['result'].value == 5
    (child,) = node.called
    assert child.process_type == ArithmeticAddCalculation.build_process_type()
    assert child.outputs.sum.value == 5
    assert set(child.inputs) == {'x', 'y', 'code'}
    assert child.get_option('custom_scheduler_commands') == '# sentinel'


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:calcjob-task')
def test_calcjob_runtime_config_uses_call_site_alias(aiida_code_installed) -> None:
    code = aiida_code_installed(default_calc_job_plugin='core.arithmetic.add', filepath_executable='/bin/bash')
    outputs, node = run_get_node(
        calcjobs.add_named,
        x=2,
        y=3,
        code=code,
        runtime_config={'sum_values': {'metadata': {'options': {'custom_scheduler_commands': '# named'}}}},
    )
    assert node.is_finished_ok
    assert outputs['result'].value == 5
    (link,) = node.base.links.get_outgoing(link_type=LinkType.CALL).all()
    assert link.link_label == 'sum_values'
    assert link.node.get_option('custom_scheduler_commands') == '# named'


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:calcjob-task')
def test_nested_calcjob_graph_forwards_runtime_config(aiida_code_installed) -> None:
    """Scoped configuration reaches `CalcJob` tasks in nested graphs."""
    code = aiida_code_installed(default_calc_job_plugin='core.arithmetic.add', filepath_executable='/bin/bash')
    outputs, node = run_get_node(
        calcjobs.add_nested,
        x=2,
        y=3,
        code=code,
        runtime_config={'add_inner': {'add_calc': {'metadata': {'label': 'nested calculation'}}}},
    )
    assert node.is_finished_ok
    assert outputs['result'].value == 5


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:calcjob-task')
def test_loop_body_calcjob_reads_runtime_config(aiida_code_installed) -> None:
    """A `CalcJob` in a loop body reads its config by static call-site name, with no loop level."""
    code = aiida_code_installed(default_calc_job_plugin='core.arithmetic.add', filepath_executable='/bin/bash')
    outputs, node = run_get_node(
        calcjobs.add_calc_in_loop,
        value=1,
        rounds=2,
        code=code,
        runtime_config={'add_calc': {'metadata': {'options': {'custom_scheduler_commands': '# loop'}}}},
    )
    assert node.is_finished_ok
    assert outputs['result'].value == 2
    jobs = {label: child for label, child in _calls(node).items() if isinstance(child, orm.CalcJobNode)}
    assert {
        label: (job.outputs.sum.value, job.get_option('custom_scheduler_commands')) for label, job in jobs.items()
    } == {
        'seed': (1, ''),
        'loop_3_iteration_0__add_calc': (3, '# loop'),
        'loop_3_iteration_1__add_calc': (2, '# loop'),
    }


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:calcjob-task')
def test_calcjob_task_chains_values(aiida_code_installed) -> None:
    """A downstream `CalcJob` call consumes the parsed output of another."""
    code = aiida_code_installed(default_calc_job_plugin='core.arithmetic.add', filepath_executable='/bin/bash')
    outputs, node = run_get_node(
        calcjobs.add_twice,
        x=2,
        y=3,
        code=code,
        runtime_config={'add_calc': {'metadata': {'options': {}}}, 'add_calc_2': {'metadata': {'options': {}}}},
    )
    assert node.is_finished_ok
    assert outputs['result'].value == 8
    assert {link.link_label for link in node.base.links.get_outgoing(link_type=LinkType.CALL).all()} == {
        'add_calc_2',
        'add_calc',
    }


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:calcjob-task')
def test_calcjob_task_omitted_runtime_config_uses_defaults(aiida_code_installed) -> None:
    """No ceremonial metadata entry is needed when the process contract is satisfied."""
    code = aiida_code_installed(default_calc_job_plugin='core.arithmetic.add', filepath_executable='/bin/bash')
    outputs, node = run_get_node(calcjobs.add_single, x=2, y=3, code=code)
    assert node.is_finished_ok
    assert outputs['result'].value == 5


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_graph_level_metadata_reaches_process() -> None:
    """Standard `metadata` reaches the graph process instead of the stash."""
    outputs, node = run_get_node(call_programs.multiply_add, x=1, y=2, z=3, metadata={'label': 'given-label'})
    assert node.is_finished_ok
    assert outputs['result'].value == 5
    assert node.label == 'given-label'
    assert 'runtime_config' not in node.base.links.get_incoming().all_link_labels()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_graph_metadata_forwards_to_launch_inputs() -> None:
    """Standard `metadata` forwards to the launch instead of vanishing into the stash."""
    launch_inputs = call_programs.multiply_add.get_launch_inputs(x=1, y=2, z=3, metadata={'store_provenance': False})
    assert launch_inputs['metadata'] == {'store_provenance': False}
    assert launch_inputs['runtime_config'] == {}


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_graph_metadata_with_nested_mapping_rejects() -> None:
    """A mapping under `metadata` names `runtime_config` instead of passing silently."""
    with pytest.raises(GraphValidationError, match='under `runtime_config`'):
        run_get_node(call_programs.multiply_add, x=1, y=2, z=3, metadata={'add_calc': {'options': {}}})


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_standard_metadata_options_pass_through() -> None:
    """The standard `options` key under `metadata` is not mistaken for call site options."""
    launch_inputs = call_programs.chain.get_launch_inputs(x=1, y=2, metadata={'options': {'resources': {}}})
    assert launch_inputs['metadata'] == {'options': {'resources': {}}}


@pytest.mark.usefixtures('aiida_profile_clean')
def test_calcjob_handle_registers_static_leaf_outputs() -> None:
    """`CalcJob` registration exposes non-metadata inputs only, with static leaf outputs."""
    spec = calcjobs.add_calc.spec()
    assert 'metadata' not in [name for name, _ in calcjobs.add_calc._task_spec.input_declaration.fields]
    assert not spec.outputs.dynamic
    assert set(spec.outputs) == {'sum', 'remote_folder', 'remote_stash', 'retrieved'}


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:workchain-task')
def test_workchain_task_runs_straight_line_graph() -> None:
    """A `WorkChain` task wires non-metadata inputs and returns the child output."""
    outputs, node = run_get_node(workchains.add_single, x=Int(2), y=Int(3))
    assert node.is_finished_ok
    assert outputs['result'].value == 5
    (child,) = node.called
    assert child.process_type == workchains.AddWorkChain.build_process_type()
    assert child.outputs.result.value == 5
    assert set(child.inputs) == {'x', 'y'}


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:workchain-task')
def test_workchain_task_chains_values() -> None:
    """A downstream `WorkChain` call consumes the output of another."""
    outputs, node = run_get_node(workchains.add_twice, x=Int(2), y=Int(3))
    assert node.is_finished_ok
    assert outputs['result'].value == 8
    assert {link.link_label for link in node.base.links.get_outgoing(link_type=LinkType.CALL).all()} == {
        'add_chain',
        'add_chain_2',
    }


@pytest.mark.usefixtures('aiida_profile_clean')
def test_workchain_handle_registers_static_leaf_outputs() -> None:
    """`WorkChain` registration exposes non-metadata inputs only, with static leaf outputs."""
    spec = workchains.add_chain.spec()
    assert 'metadata' not in {name for name, _ in workchains.add_chain._task_spec.input_declaration.fields}
    assert not spec.outputs.dynamic
    assert set(spec.outputs) == {'result'}


@pytest.mark.usefixtures('aiida_profile_clean')
def test_workchain_handle_accepts_plain_values() -> None:
    """Process handles pass raw inputs through; the process prepares and validates them."""
    assert workchains.add_chain.get_launch_inputs(x=2, y=3) == {'x': 2, 'y': 3}
    outputs, node = run_get_node(workchains.add_chain, x=2, y=3)
    assert node.is_finished_ok
    assert outputs['result'].value == 5


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_begin_loop_missing_condition_port_names_loop() -> None:
    """A loop dispatch without its condition port names the loop instead of raising `KeyError`."""
    spec = loops.countdown.build()._require_template()
    state = GraphRun(spec, given={'value': 3})
    with pytest.raises(GraphRuntimeError, match='loop `loop_1` is missing its condition port'):
        state.step()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_continue_loop_missing_condition_port_names_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """A loop iteration without its condition port names the loop instead of raising `KeyError`."""
    import aiida.engine.processes.graphs.run as run_module

    class _Finished:
        pk = 111
        is_finished_ok = True
        is_failed = False
        outputs: t.ClassVar[dict[str, t.Any]] = {}

    monkeypatch.setattr(run_module, 'load_node', lambda _pk: _Finished())
    state = GraphRun(loops.countdown.build()._require_template(), given={'value': 3, 'condition': True})
    [decrement] = state.step().starts
    assert decrement.call_link_label == 'loop_1_iteration_0__decrement'
    state.completed(decrement.key, 111)
    [is_positive] = state.step().starts
    assert is_positive.call_link_label == 'loop_1_iteration_0__is_positive'
    state.completed(is_positive.key, 112)
    with pytest.raises(GraphRuntimeError, match='loop `loop_1` is missing its condition port'):
        state.step()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_is_finished_ok_caches_per_node(monkeypatch: pytest.MonkeyPatch) -> None:
    """Repeated finished checks load each node once."""
    import aiida.engine.processes.graphs.run as run_module

    calls: list[int] = []

    class _Finished:
        is_finished_ok = True

    def counting(pk: int):
        calls.append(pk)
        return _Finished()

    monkeypatch.setattr(run_module, 'load_node', counting)
    state = GraphRun(loops.countdown.build()._require_template(), given={'value': 3, 'condition': True})
    assert state._is_finished_ok(111) is True
    assert state._is_finished_ok(111) is True
    assert calls == [111]


@pytest.mark.requires_broker
@pytest.mark.parametrize(('flag', 'expected'), [pytest.param(True, 0, id='if'), pytest.param(False, 3, id='else')])
def test_generic_loop_template_runs_on_daemon(submit_and_await, flag, expected) -> None:
    """Solved generics with a loop arm survive template serialization."""
    spec = call_programs.daemon_proving.build()._require_template()
    node = submit_and_await(GraphProcess, graph=Dict(dict=spec.to_dict()), graph_inputs={'x': 2, 'flag': flag})
    assert node.is_finished_ok
    assert node.outputs.result.value == expected


@pytest.mark.requires_broker
def test_graph_with_unimportable_executors_runs_on_daemon(submit_and_await) -> None:
    """A graph whose task executors only resolve through payloads runs on the daemon."""
    import base64
    import dataclasses

    from aiida.common import _callables as callables
    from aiida.engine.processes.graphs.ir import ExecutorReference, ProcessTask, TaskIR

    def payload_task(task: ProcessTask) -> ProcessTask:
        payload = base64.b64encode(callables.dumps(task.spec.process_class)).decode('ascii')
        spec = TaskIR(
            identifier=task.spec.identifier,
            executor=ExecutorReference(module='__main__', name=task.spec.identifier, payload=payload),
        )
        return dataclasses.replace(task, spec=spec)

    spec = call_programs.chain.build()._require_template()
    spec = dataclasses.replace(
        spec, steps=tuple(payload_task(task) for task in spec.steps if isinstance(task, ProcessTask))
    )
    node = submit_and_await(GraphProcess, graph=Dict(dict=spec.to_dict()), graph_inputs={'x': 2, 'y': 3}, timeout=120)
    assert node.is_finished_ok
    assert node.outputs.result.value == 8


@pytest.mark.xfail(strict=True, reason='parity:data-ports')
def test_sibling_module_task_resolves_through_payload(tmp_path, monkeypatch) -> None:
    """A task from an uninstalled sibling module loads without importing it."""
    import importlib
    import sys

    monkeypatch.syspath_prepend(str(tmp_path))
    (tmp_path / 'sib_tasks.py').write_text(
        'from aiida.engine.processes.graphs.lowering import task\n'
        '\n'
        'OFFSET = 10\n'
        '\n'
        'def _helper(x: int) -> int:\n'
        '    return x + OFFSET\n'
        '\n'
        '@task\n'
        'def add(x: int, y: int) -> int:\n'
        '    return _helper(x) + y\n'
    )
    spec = importlib.import_module('sib_tasks').add._task_spec
    assert spec.executor.payload is not None
    monkeypatch.setitem(sys.modules, 'sib_tasks', None)
    assert sorted(spec.executor.load().spec().inputs) == ['metadata', 'x', 'y']


@pytest.fixture
def shell_code(aiida_code_installed):
    """Return a factory for a `core.shell` code running one system command."""
    import shutil

    def factory(command: str):
        return aiida_code_installed(
            label=command, default_calc_job_plugin='core.shell', filepath_executable=shutil.which(command)
        )

    return factory


@pytest.fixture
def text_file():
    """Return a stored-on-use text file with three words."""
    import io

    from aiida.orm import SinglefileData

    return SinglefileData(io.BytesIO(b'one two three\n'), filename='text.txt')


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:shelljob-task')
def test_shelljob_task_wires_declared_dynamic_ports(shell_code, text_file) -> None:
    """Declared `ShellJob` ports wire a dynamic output into a dynamic input namespace."""
    outputs, node = run_get_node(
        shelljobs.copy_and_count,
        text=text_file,
        cat_code=shell_code('cat'),
        wc_code=shell_code('wc'),
        cat_arguments=['{text}'],
        wc_arguments=['-w', '{text}'],
        runtime_config={'cat': {'metadata': {'options': {}}}, 'count_words': {'metadata': {'options': {}}}},
    )
    assert node.is_finished_ok
    assert outputs['result'].get_content().split()[0] == '3'
    copied = node.base.links.get_outgoing(link_label_filter='cat').one().node
    counted = node.base.links.get_outgoing(link_label_filter='count_words').one().node
    assert counted.inputs.nodes.text.uuid == copied.outputs.stdout.uuid


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:shelljob-task')
def test_shelljob_task_missing_declared_output_fails_task(shell_code, text_file) -> None:
    """A finished task without a declared output fails the graph, naming the output."""
    _, node = run_get_node(
        shelljobs.expect_unproduced,
        text=text_file,
        code=shell_code('cat'),
        arguments=['{text}'],
        runtime_config={'unproduced': {'metadata': {'options': {}}}},
    )
    assert node.exit_status == GraphProcess.exit_codes.ERROR_TASK_FAILED.status
    (child,) = node.called
    assert child.is_finished_ok
    reports = [log.message for log in orm.Log.collection.get_logs_for(node)]
    assert any(
        report.endswith("step `unproduced` finished without its declared outputs ['missing_txt']") for report in reports
    )


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'command, arguments, expected, status',
    [
        pytest.param('false', [], 'recovered from 400', 0, id='mapped-failure'),
        pytest.param(
            'cat',
            ['{text}'],
            'one two three\n',
            0,
            id='success',
            marks=pytest.mark.xfail(strict=True, reason='parity:shelljob-task'),
        ),
        pytest.param(
            'sh',
            ['-c', 'echo boom 1>&2'],
            None,
            400,
            id='unmapped-failure',
            marks=pytest.mark.xfail(strict=True, reason='parity:shelljob-task'),
        ),
    ],
)
@pytest.mark.xfail(strict=True, reason='parity:shelljob-task')
def test_shelljob_task_declared_failure_branches(shell_code, text_file, command, arguments, expected, status) -> None:
    """A mapped calculation failure recovers; an unmapped one fails the graph."""
    outputs, node = run_get_node(
        shelljobs.recover_failing,
        text=text_file,
        code=shell_code(command),
        arguments=arguments,
        runtime_config={'fail': {'metadata': {'options': {}}}},
    )
    assert node.exit_status == status
    if expected is None:
        assert outputs == {}
        assert node.base.links.get_outgoing(link_type=LinkType.CALL).all_link_labels() == ['fail']
    else:
        assert node.is_finished_ok
        assert outputs['result'].value == expected


@pytest.mark.xfail(strict=True, reason='parity:shelljob-task')
def test_shelljob_task_declarations_round_trip() -> None:
    """Declared ports survive serialization, and the shared class spec stays dynamic."""
    from aiida.calculations.shell import ShellJob

    rebuilt = _roundtrip(shelljobs.copy_and_count)
    task = rebuilt.step('cat')
    assert sorted(task.spec.outputs) == ['remote_folder', 'remote_stash', 'retrieved', 'stdout']
    assert list(task.spec.inputs['nodes']) == ['text']
    assert ShellJob.spec().outputs.dynamic
    assert ShellJob.spec().inputs['nodes'].dynamic
    assert list(ShellJob.spec().inputs['nodes']) == []


@pytest.mark.xfail(strict=True, reason='parity:shelljob-task')
def test_shelljob_task_rejects_mistyped_declared_input() -> None:
    """Wiring a value into a declared port checks the declared node type."""
    with pytest.raises(GraphTypeCheckError):
        shelljobs.mistyped.build()


@pytest.mark.parametrize(
    'declarations, match',
    [
        pytest.param({}, 'declare the outputs of a dynamic namespace', id='undeclared-outputs'),
        pytest.param(
            {'inputs': {'arguments': SinglefileData}, 'outputs': {'stdout': SinglefileData}},
            '`arguments` is already a declared port',
            id='static-port',
        ),
        pytest.param(
            {'inputs': {'code': {'x': SinglefileData}}, 'outputs': {'stdout': SinglefileData}},
            '`code` is already a declared port',
            id='static-namespace',
        ),
        pytest.param(
            {'inputs': {'nodes': {'x': int}}, 'outputs': {'stdout': SinglefileData}},
            'takes `Data` subclasses',
            id='python-type',
        ),
        pytest.param(
            {'outputs': {'nested': {'a': SinglefileData}}},
            'task outputs are leaves',
            id='output-namespace',
        ),
    ],
)
def test_shelljob_task_rejects_invalid_declarations(declarations, match) -> None:
    """Declarations only fix names inside dynamic namespaces, with node types."""
    from aiida.calculations.shell import ShellJob

    with pytest.raises(GraphTypeCheckError, match=match):
        task(ShellJob, **declarations)


def test_function_task_rejects_port_declarations() -> None:
    """Task functions declare their ports through annotations alone."""
    with pytest.raises(GraphTypeCheckError, match='declare their ports through annotations'):
        task(shelljobs.double, outputs={'result': Int})


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, linked, launch',
    [
        pytest.param(shelljobs.run_remote_none_in_task_call, False, {}, id='unwired'),
        pytest.param(
            shelljobs.run_remote_from_previous_task,
            True,
            {},
            id='wired',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            shelljobs.run_remote_none_in_graph_signature,
            False,
            {'remote': None},
            id='graph-input-none',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            shelljobs.run_remote_none_in_graph_signature,
            False,
            {},
            id='graph-input-omitted',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
    ],
)
@pytest.mark.xfail(strict=True, reason='parity:data-ports')
def test_declared_optional_input_runs(
    shell_code, text_file, declaration: GraphHandle, linked: bool, launch: dict[str, t.Any]
) -> None:
    """An unwired optional input stays out of the launch; a wired one arrives."""
    outputs, node = run_get_node(
        declaration,
        text=text_file,
        code=shell_code('cat'),
        arguments=['{text}'],
        **launch,
    )
    assert node.is_finished_ok
    assert outputs['result'].get_content() == 'one two three\n'
    calls = node.base.links.get_outgoing(link_type=LinkType.CALL).nested()
    incoming = [link.link_label for link in calls['rerun'].base.links.get_incoming().all()]
    assert ('remote_folder' in incoming) == linked
    if linked:
        assert calls['rerun'].inputs.remote_folder.uuid == calls['cat'].outputs.remote_folder.uuid


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration',
    [
        pytest.param(task_graphs.generic_breaks, id='graph-output'),
        pytest.param(
            task_graphs.generic_breaks_downstream,
            id='downstream-task',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
    ],
)
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_generic_task_breaking_narrowed_type_fails_task(declaration: GraphHandle) -> None:
    """A generic task breaking its narrowed output fails as a task, and its dependents never start."""
    _, node = run_get_node(declaration, a=2)
    assert node.exit_status == GraphProcess.exit_codes.ERROR_TASK_FAILED.status
    called = node.base.links.get_outgoing(link_type=LinkType.CALL).all_link_labels()
    assert called == ['to_float']
    reports = [log.message for log in orm.Log.collection.get_logs_for(node)]
    assert any(
        report.endswith('step `to_float` returned `Float` for port `result`, expected `Int`') for report in reports
    )


@pytest.mark.xfail(strict=True, reason='parity:typecheck')
@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(('flag', 'expected'), [(True, 3), (False, 'label')])
def test_branch_joins_different_types(flag: bool, expected: int | str) -> None:
    spec = _roundtrip(branches.alias_union)
    inputs = {'value': 3, 'label': 'label', 'flag': flag}
    outputs, node = run_get_node(GraphProcess, **GraphProcess._launch_inputs(spec, inputs))
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.xfail(strict=True, reason='parity:typecheck')
@pytest.mark.parametrize('declaration', [branches.optional_second, branches.optional_first])
def test_branch_with_optional_arm_cannot_feed_expression(declaration: GraphHandle) -> None:
    with pytest.raises(GraphLanguageError, match='operand may be absent'):
        declaration.build()


@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(
            loops.plain_state,
            {'remaining': 3, 'running': True},
            0,
            id='plain-state',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            loops.plain_state,
            {'remaining': 3, 'running': False},
            3,
            id='skipped-state',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(loops.plain_condition, {'value': 3}, 0, id='plain-condition'),
        pytest.param(
            branches.expression_arm,
            {'value': 2, 'flag': True},
            3,
            id='expression-arm',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            branches.expression_arm,
            {'value': 2, 'flag': False},
            2,
            id='skipped-arm',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(
            branches.captured_input_member,
            {'value': 7, 'flag': True},
            7,
            id='captured-member',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
    ],
)
@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_regions_carry_plain_values(
    declaration: GraphHandle[t.Any, t.Any], inputs: dict[str, t.Any], expected: int
) -> None:
    """Expressions can update region bindings consumed by a subsequent task."""
    template: GraphIR = _roundtrip(declaration=declaration)
    outputs, node = run_get_node(GraphHandle(template), **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.parametrize(
    ('declaration', 'producer'),
    [
        pytest.param(loops.plain_state_output, 'loop `loop_1`', id='loop-state'),
        pytest.param(
            branches.expression_arm_output,
            'branch `branch_1`',
            id='branch-state',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
    ],
)
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_region_plain_values_cannot_be_graph_outputs(declaration: GraphHandle[t.Any, t.Any], producer: str) -> None:
    """A process boundary still requires a stored node after a region completes."""
    with pytest.raises(GraphTypeCheckError) as caught:
        declaration.build()
    assert str(caught.value) == (
        f'graph output `result` cannot return a plain Python value from {producer}; return a stored node from a task.'
    )


@pytest.mark.parametrize(
    ('flag', 'expected'),
    [
        pytest.param(
            True,
            0,
            id='entered',
            marks=pytest.mark.xfail(strict=True, reason='parity:typecheck'),
        ),
        pytest.param(False, 2, id='skipped'),
    ],
)
@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_nested_loop_preserves_native_region_state(flag: bool, expected: int) -> None:
    """A loop header captured from a branch arm keeps its expression result native."""
    template: GraphIR = _roundtrip(declaration=branches.expression_state_loop_arm)
    branch = template.step('branch_1')
    assert isinstance(branch, BranchControl)
    loop = next(step for step in branch.body.steps if isinstance(step, LoopControl))
    assert isinstance(loop, LoopControl)
    assert loop.initial_state.select('remaining') == LeafPortDeclaration(types=(int,))
    outputs, node = run_get_node(GraphHandle(template), value=3, flag=flag)
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.xfail(strict=True, reason='parity:data-ports')
def test_nested_loop_keeps_stored_task_capture() -> None:
    """A task-produced namespace keeps its node types through branch and loop regions."""
    template: GraphIR = _roundtrip(declaration=branches.loop_arm_namespace)
    branch = template.step('branch_1')
    assert isinstance(branch, BranchControl)
    loop = next(step for step in branch.body.steps if isinstance(step, LoopControl))
    assert isinstance(loop, LoopControl)
    captured = branch.body.input_declaration.select('pair')
    assert isinstance(captured, PortNamespaceDeclaration)
    assert captured.select('product') == LeafPortDeclaration(types=(Int,))
    assert loop.initial_state.select('pair') == captured


@pytest.mark.xfail(strict=True, reason='parity:data-ports')
def test_nested_loop_rejects_native_retyping_of_stored_capture() -> None:
    """A node-backed region input cannot be retyped as a native loop binding."""
    template: GraphIR = branches.loop_arm_namespace.build()._require_template()
    branch = template.step('branch_1')
    assert isinstance(branch, BranchControl)
    loop = next(step for step in branch.body.steps if isinstance(step, LoopControl))
    assert isinstance(loop, LoopControl)
    captured = loop.initial_state.select('pair')
    assert isinstance(captured, PortNamespaceDeclaration)
    native = PortNamespaceDeclaration(
        fields=tuple((name, LeafPortDeclaration(types=(int,))) for name, _ in captured.fields)
    )
    initial = PortNamespaceDeclaration(
        fields=tuple(
            (name, native if name == 'pair' else declaration) for name, declaration in loop.initial_state.fields
        )
    )
    with pytest.raises(GraphTypeCheckError, match=r'loop `loop_2` state `pair`.*`Int` cannot feed `int`'):
        GraphIR.from_dict(
            replace(
                branch.body,
                steps=tuple(
                    replace(loop, initial_state=initial) if step is loop else step for step in branch.body.steps
                ),
            ).to_dict()
        )


@pytest.mark.xfail(strict=True, reason='parity:data-ports')
def test_nested_loop_rejects_incompatible_native_capture() -> None:
    """A captured native string cannot masquerade as an integer loop input."""
    template: GraphIR = branches.expression_state_loop_arm.build()._require_template()
    branch = template.step('branch_1')
    assert isinstance(branch, BranchControl)
    with pytest.raises(GraphTypeCheckError, match=r'`Str` cannot feed `Int`'):
        replace(
            branch.body,
            input_declaration=PortNamespaceDeclaration(fields=(('remaining', LeafPortDeclaration(types=(str,))),)),
        )


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_serialized_root_loop_rejects_native_initial_state() -> None:
    """Only the process boundary checks that root inputs enter loop state as stored nodes."""
    template: GraphIR = loops.plain_state.build()._require_template()
    loop = template.step('loop_1')
    assert isinstance(loop, LoopControl)
    assert template.steps[0] == loop
    initial = PortNamespaceDeclaration(
        fields=tuple(
            (name, LeafPortDeclaration(types=(int,)) if name == 'remaining' else declaration)
            for name, declaration in loop.initial_state.fields
        )
    )
    invalid: GraphIR = GraphIR.from_dict(
        replace(template, steps=(replace(loop, initial_state=initial), *template.steps[1:])).to_dict()
    )
    with pytest.raises(GraphTypeCheckError, match=r'loop `loop_1` state `remaining`.*`Int` cannot feed `int`'):
        GraphProcess(inputs={'graph': Dict(dict=invalid.to_dict()), 'graph_inputs': {'remaining': 3, 'running': True}})


@pytest.fixture
def plain_output_template() -> GraphIR:
    """A generic region template whose carried expression is exposed as a result."""
    template: GraphIR = loops.plain_state.build()._require_template()
    region: GraphIR = replace(
        template,
        outputs={'result': Endpoint(step=template.step('loop_1').id, port='remaining')},
        output_typehints={},
    )
    return GraphIR.from_dict(region.to_dict())


@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_stored_graph_rejects_plain_outputs(plain_output_template: GraphIR) -> None:
    """A stored declaration must satisfy the process output contract when built."""
    with pytest.raises(GraphTypeCheckError) as caught:
        GraphHandle(plain_output_template)
    assert str(caught.value) == (
        'graph output `result` cannot return a plain Python value from loop `loop_1`; return a stored node from a task.'
    )


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_graph_process_rejects_plain_outputs(plain_output_template: GraphIR) -> None:
    """Direct process launch validates the output boundary of serialized templates."""
    with pytest.raises(GraphTypeCheckError) as caught:
        GraphProcess(
            inputs={
                'graph': Dict(dict=plain_output_template.to_dict()),
                'graph_inputs': {'remaining': 3, 'running': True},
            }
        )
    assert str(caught.value) == (
        'graph output `result` cannot return a plain Python value from loop `loop_1`; return a stored node from a task.'
    )


@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_graph_call_in_region_rejects_plain_outputs(plain_output_template: GraphIR) -> None:
    """Deserializing a region still validates process boundaries of its graph calls."""
    branch = branches.expression_arm.build()._require_template().step('branch_1')
    assert isinstance(branch, BranchControl)
    call: GraphCall = GraphCall(id=StepId(999), name='plain_output', body=plain_output_template)
    stored: dict[str, t.Any] = branch.body.to_dict()
    stored['tasks'].append(call.to_dict())
    with pytest.raises(GraphTypeCheckError, match=r'step `plain_output` declares ports the spec cannot represent'):
        GraphIR.from_dict(stored)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_region_alias_preserves_input_node() -> None:
    """An untouched region binding returns the original stored graph input."""
    value: Int = Int(2).store()
    outputs, node = run_get_node(branches.alias_inputs, value=value, other=10, flag=True)
    assert node.is_finished_ok
    assert outputs['result'].uuid == value.uuid


@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_skipped_loop_cannot_return_native_value_as_node() -> None:
    with pytest.raises(GraphTypeCheckError) as caught:
        loops.native_initial_state.build()
    assert str(caught.value) == (
        'graph output `result` cannot return a plain Python value from loop `loop_2`; return a stored node from a task.'
    )


@pytest.mark.xfail(strict=True, reason='parity:data-ports')
@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(('condition', 'expected'), [(False, 5), (True, 2)])
def test_consumer_accepts_python_and_orm_loop_values(condition: bool, expected: int) -> None:
    outputs, node = run_get_node(loops.consume_native_initial_state, value=2, condition=condition)
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_loop_rejects_feedback_outside_initial_contract() -> None:
    with pytest.raises(GraphTypeCheckError, match=r'loop `loop_1` state `value` has incompatible types'):
        loops.undeclared_loop_alternative.build()


@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_loop_rejects_missing_required_feedback() -> None:
    with pytest.raises(GraphTypeCheckError, match=r'loop .* state `value` may omit a required value on feedback'):
        loops.missing_required_feedback.build()


@pytest.mark.xfail(strict=True, reason='parity:typecheck')
@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(('rounds', 'expected'), [(0, '3'), (2, 5)])
def test_loop_accepts_feedback_within_declared_union(rounds: int, expected: str | int) -> None:
    spec = _roundtrip(loops.loop_join)
    inputs = {'value': '3', 'rounds': rounds}
    outputs, node = run_get_node(GraphProcess, **GraphProcess._launch_inputs(spec, inputs))
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_in_process_tasks_do_not_write_checkpoints(runner, monkeypatch: pytest.MonkeyPatch) -> None:
    from aiida.engine.persistence import AiidaCheckpointPersister

    saved = []
    save_checkpoint = AiidaCheckpointPersister.save_checkpoint

    def record_checkpoint(self, process, *args, **kwargs):
        saved.append(process)
        return save_checkpoint(self, process, *args, **kwargs)

    monkeypatch.setattr(AiidaCheckpointPersister, 'save_checkpoint', record_checkpoint)
    monkeypatch.setattr(runner, '_persister', AiidaCheckpointPersister())
    process = GraphProcess(inputs=call_programs.chain.get_launch_inputs(x=2, y=3), runner=runner)
    try:
        process.execute()
        assert process.node.is_finished_ok
        assert process.outputs['result'].value == 8
        assert saved
        assert all(checkpointed is process for checkpointed in saved)
    finally:
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:dataflow')
def test_dataflow_function_tasks_submit_with_pending_child(monkeypatch: pytest.MonkeyPatch) -> None:
    """Function tasks inside a dataflow block submit alongside an independent child."""
    from aiida.engine.processes.states import Wait

    process = GraphProcess(inputs=workchains.independent_workchain_and_function_chain.get_launch_inputs(value=7))
    pending = workchains.AddWorkChain(inputs={'x': Int(7), 'y': Int(7)}, runner=process.runner)
    monkeypatch.setattr(process, 'submit', lambda *_args, **_kwargs: pending.node)
    try:
        assert isinstance(process._do_step(), Wait)
        run = process._run_state
        assert {run.graph.step(step_id).name for [(step_id, _)] in run.pending} == {'add_chain', 'decrement'}
        assert {run.graph.step(step_id).name for [(step_id, _)] in run.dispatched} == {'add_chain', 'decrement'}
    finally:
        pending.close()
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:typecheck')
def test_nested_graph_wait_preserves_order_and_checkpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pending GraphCall blocks an order-only successor and survives checkpoint restoration."""
    from aiida.engine.processes.graphs.ir import OrderDependency
    from aiida.engine.processes.persistence import CheckpointPayload
    from aiida.engine.processes.states import Wait

    graph = call_programs.nested_then_independent.build()._require_template()
    child, successor = graph.steps
    assert OrderDependency(source=child.id, target=successor.id) in graph.dependencies
    process = GraphProcess(inputs=GraphProcess._launch_inputs(graph, {'x': 2, 'y': 3}))
    pending = GraphProcess(inputs=call_programs.chain.get_launch_inputs(x=2, y=3), runner=process.runner)
    monkeypatch.setattr(process, 'submit', lambda *_args, **_kwargs: pending.node)
    watched = []
    monkeypatch.setattr(process.runner, 'call_on_process_finish', lambda pk, _callback: watched.append(pk))
    try:
        assert isinstance(process._do_step(), Wait)
        assert process._run_state.done == {}
        assert process._run_state.pending == {((child.id, 0),): pending.node.pk}
        bundle = CheckpointPayload.from_object(process)
        expected = process._run_state.to_dict()
        process.close()
        restored = bundle.decode()
        try:
            assert restored._run_state.to_dict() == expected
            assert watched == [pending.node.pk]
            assert restored._run_state.step().starts == []
        finally:
            restored.close()
    finally:
        pending.close()
        process.close()
