###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Branch arms holding several statements, and the names that leave the branch."""

import inspect

import pytest

from aiida.common.exceptions import GraphLanguageError
from aiida.common.links import LinkType
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.ir import BranchControl, GraphIR
from aiida.engine.processes.graphs.lowering import GraphHandle
from aiida.orm import Float, Int, Node
from tests.engine.processes.graphs.programs import branches

pytestmark = pytest.mark.presto


def _branch(declaration: GraphHandle) -> BranchControl:
    """Return the single top-level branch step of a built graph."""
    [branch] = [step for step in declaration.build().steps if isinstance(step, BranchControl)]
    return branch


@pytest.mark.parametrize(
    ('declaration', 'names'),
    [
        pytest.param(branches.two_statement_arms, ['total'], id='arm-only-temporary'),
        pytest.param(branches.three_statement_arms, ['first', 'second', 'third'], id='assigned-in-all-arms'),
        pytest.param(branches.partial_prior_binding, ['count', 'total'], id='prior-binding'),
        pytest.param(branches.elif_chain, ['total'], id='elif-chain'),
        pytest.param(branches.unpack_in_arm, ['total'], id='unpack'),
        pytest.param(branches.nested_in_arm, ['total'], id='nested-loop-and-branch'),
        pytest.param(branches.loop_arm_two_names, ['step', 'total'], id='loop-rebinds-two-names'),
    ],
)
def test_branch_outputs(declaration: GraphHandle, names: list[str]) -> None:
    """A branch exposes each name every arm assigns or a prior binding holds, and no name that stays inside one arm."""
    branch = _branch(declaration)
    assert [name for name, _ in branch.output_declaration.fields] == names
    assert list(branch.body.outputs) == list(branch.otherwise.outputs) == names
    spec = declaration.build()
    assert GraphIR.from_dict(spec.to_dict()).to_dict() == spec.to_dict()


def test_branch_output_types_join_across_arms() -> None:
    """The type of a branch output joins the types the arms assign."""
    assert _branch(branches.joined_arm_types).output_declaration.select('total').types == (Int, Float)


def _call_paths(node: Node) -> list[str]:
    """Return the `/`-joined CALL link labels of every process the node calls, directly or through subgraphs."""
    paths: list[str] = []
    for link in node.base.links.get_outgoing(link_type=LinkType.CALL).all():
        paths.append(link.link_label)
        paths.extend(f'{link.link_label}/{path}' for path in _call_paths(link.node))
    return sorted(paths)


def _loop_calls(prefix: str, names: tuple[str, ...]) -> list[str]:
    """Return the call paths of a three-iteration loop `loop_2` dispatched under `prefix`."""
    iterations = [f'{prefix}/loop_2_iteration_{index}' for index in range(3)]
    return [*iterations, *(f'{iteration}/{name}' for iteration in iterations for name in names)]


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'inputs', 'outputs', 'calls'),
    [
        pytest.param(
            branches.two_statement_arms,
            {'value': 2, 'refine': True},
            {'result': 13},
            ['branch_1', 'branch_1/add', 'branch_1/add_2'],
            id='two-statements-taken',
        ),
        pytest.param(
            branches.two_statement_arms,
            {'value': 2, 'refine': False},
            {'result': 4},
            ['branch_1', 'branch_1/add'],
            id='two-statements-otherwise',
        ),
        pytest.param(
            branches.three_statement_arms,
            {'value': 2, 'flag': True},
            {'first': 3, 'third': 5},
            ['branch_1', 'branch_1/add', 'branch_1/add_2', 'branch_1/add_3'],
            id='three-statements-taken',
        ),
        pytest.param(
            branches.three_statement_arms,
            {'value': 2, 'flag': False},
            {'first': 12, 'third': 32},
            ['branch_1', 'branch_1/add', 'branch_1/add_2', 'branch_1/add_3'],
            id='three-statements-otherwise',
        ),
        pytest.param(
            branches.partial_prior_binding,
            {'value': 2, 'flag': True},
            {'total': 13, 'count': 3},
            ['add', 'add_2', 'branch_3', 'branch_3/add', 'branch_3/add_2'],
            id='prior-binding-rebound',
        ),
        pytest.param(
            branches.partial_prior_binding,
            {'value': 2, 'flag': False},
            {'total': 3, 'count': 4},
            ['add', 'add_2', 'branch_3', 'branch_3/add'],
            id='prior-binding-kept',
        ),
        pytest.param(
            branches.unpack_in_arm,
            {'value': 2, 'flag': True},
            {'result': 11},
            ['branch_1', 'branch_1/add', 'branch_1/arithmetic_pair'],
            id='unpack',
        ),
        pytest.param(
            branches.elif_chain,
            {'value': 2, 'low': True, 'high': True},
            {'result': 4},
            ['branch_1', 'branch_1/add', 'branch_1/add_2'],
            id='elif-chain-if',
        ),
        pytest.param(
            branches.elif_chain,
            {'value': 2, 'low': False, 'high': True},
            {'result': 22},
            ['branch_1', 'branch_1/branch_1', 'branch_1/branch_1/add', 'branch_1/branch_1/add_2'],
            id='elif-chain-elif',
        ),
        pytest.param(
            branches.elif_chain,
            {'value': 2, 'low': False, 'high': False},
            {'result': 102},
            ['branch_1', 'branch_1/branch_1', 'branch_1/branch_1/add'],
            id='elif-chain-else',
        ),
        pytest.param(
            branches.nested_in_arm,
            {'value': 2, 'flag': True, 'flip': True},
            {'result': 10},
            sorted(
                [
                    'add',
                    'branch_2',
                    'branch_2/branch_3',
                    'branch_2/branch_3/add',
                    'branch_2/is_positive',
                    *_loop_calls('branch_2', ('decrement', 'is_positive')),
                ]
            ),
            id='nested-flip',
        ),
        pytest.param(
            branches.nested_in_arm,
            {'value': 2, 'flag': False, 'flip': True},
            {'result': 103},
            ['add', 'branch_2', 'branch_2/add'],
            id='nested-otherwise',
        ),
        pytest.param(
            branches.loop_arm_two_names,
            {'value': 2, 'flag': True},
            {'result': 0},
            sorted(
                [
                    'add',
                    'branch_3',
                    'branch_3/is_positive',
                    'decrement',
                    *_loop_calls('branch_3', ('decrement', 'decrement_2', 'is_positive')),
                ]
            ),
            id='loop-rebinds-two-names',
        ),
    ],
)
def test_multi_statement_arms_run(
    declaration: GraphHandle, inputs: dict[str, object], outputs: dict[str, int], calls: list[str]
) -> None:
    """Only the taken arm runs, its call sites in source order inside the branch subgraph."""
    results, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert {name: value.value for name, value in results.items()} == outputs
    assert _call_paths(node) == calls


@pytest.mark.usefixtures('aiida_profile_clean')
def test_arm_without_assignment_forwards_prior_node() -> None:
    """An arm that does not assign a prior name returns the node bound before the branch."""
    results, node = run_get_node(branches.partial_prior_binding, value=2, flag=False)
    prior = node.base.links.get_outgoing(link_label_filter='add').one().node
    assert results['total'].uuid == prior.outputs.result.uuid


@pytest.mark.parametrize(
    ('declaration', 'keyword', 'gap'),
    [
        pytest.param(
            branches.partial_unbound,
            '    if flag:',
            'the `else` arm of the `if` at line {line} does not assign it',
            id='else-arm',
        ),
        pytest.param(
            branches.missing_else_unbound,
            '    if flag:',
            'the `if` at line {line} has no `else` arm to assign it',
            id='missing-else',
        ),
        pytest.param(
            branches.nested_missing_else_unbound,
            '    if flag:',
            'the `if` at line {line} has no `else` arm to assign it',
            id='nested-missing-else',
        ),
        pytest.param(
            branches.elif_unbound,
            '    elif high:',
            'the `elif` at line {line} has no `else` arm to assign it',
            id='elif-missing-else',
        ),
    ],
)
def test_name_unassigned_by_an_arm_rejected(declaration: GraphHandle, keyword: str, gap: str) -> None:
    """A name some arms leave unassigned, without a prior binding, fails where the return uses it."""
    lines, first = inspect.getsourcelines(declaration.function)
    [use] = [index for index, line in enumerate(lines) if line.strip().startswith('return ')]
    [branch] = [index for index, line in enumerate(lines) if line.startswith(keyword)]
    text = lines[use].rstrip('\n')
    name = text.split()[-1]
    column = text.index(name) + 1
    with pytest.raises(GraphLanguageError) as caught:
        declaration.build()
    assert str(caught.value) == (
        f'{inspect.getsourcefile(declaration.function)}:{first + use}:{column}: {declaration.identifier}: '
        + f'`{name}` has no value after the branch: {gap.format(line=first + branch)}; '
        + f'assign `{name}` before the `if` or in every arm'
        + f'\n    {text}\n    {" " * (column - 1)}^'
    )
