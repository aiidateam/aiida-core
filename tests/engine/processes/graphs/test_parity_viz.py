###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file       #
# For further information please visit http://www.aiida.net               #
###########################################################################

import pytest

from aiida.engine.processes.graphs.viz import _label, _node_id, to_mermaid
from tests.engine.processes.graphs.programs import branches, calls, loops, ports

pytestmark = pytest.mark.presto


@pytest.mark.parametrize(
    ('declaration', 'present', 'absent'),
    [
        pytest.param(
            calls.diamond,
            [
                'flowchart TD',
                'in__x{{x}}',
                'in__x -->|x| step_0',
                'in__x -->|x| step_1',
                'step_0 -->|result -> x| step_2',
                'step_1 -->|result -> y| step_2',
                'step_2 -->|result| out__result',
            ],
            [],
            id='diamond',
        ),
        pytest.param(
            calls.nested_multiply_add,
            [
                'step_0["multiply_add"]',
                'step_0__step_0["multiply_add/multiply"]',
                'step_0 --> step_0__in__x',
                'step_0 -->|result -> x| step_1',
            ],
            ['-.->', 'step_0__in__x{{x}}\n    step_0__in__x{{x}}'],
            id='nested',
        ),
        pytest.param(
            branches.external_choice,
            [
                'step_0["branch_1"]',
                'step_0__step_0["branch_1/add"]',
                'step_0__otherwise__step_0["branch_1/otherwise/add"]',
                'step_0 --> step_0__in__value',
                'step_0__in__value -->|x| step_0__step_0',
                'step_0 --> step_0__otherwise__in__value',
                'step_0__otherwise__in__value -->|x| step_0__otherwise__step_0',
                'step_0 -->|selected_branch| out__result',
            ],
            ['-.->'],
            id='branch',
        ),
        pytest.param(
            ports.nested_outputs,
            [
                'out__outer__inner[/outer.inner/]',
                'step_0 -->|result| out__outer__inner',
            ],
            ['out__outer[/outer/]'],
            id='nested-output',
        ),
        pytest.param(
            loops.countdown,
            [
                'step_0["loop_1"]',
                'step_0 --> step_0__in__value',
                'step_0 --> step_0__in__condition',
                'step_0__step_0 -->|result -> value| step_0__step_1',
                'step_0 -->|value| out__result',
            ],
            ['-.->', 'step_0__in__value{{value}}\n    step_0__in__value{{value}}'],
            id='loop',
        ),
        pytest.param(
            ports.nested_passthrough,
            ['in__config{{config}}', 'in__config -->|config.settings.count| out__result'],
            ['in__config_settings_count'],
            id='passthrough',
        ),
    ],
)
@pytest.mark.xfail(strict=True, reason='parity:viz')
def test_renders_wirings(declaration, present: list[str], absent: list[str]) -> None:
    """Graphs render wirings and inputs as Mermaid flowcharts."""
    chart = to_mermaid(declaration.build()._require_template())
    assert chart.startswith('flowchart TD\n')
    for fragment in present:
        assert fragment in chart
    for fragment in absent:
        assert fragment not in chart


def test_label_neutralizes_hostile_characters() -> None:
    """Quotes, pipes, and backslashes cannot break the Mermaid label syntax."""
    assert _label('say "hi" | now\\soon') == "say 'hi' / now\\\\soon"


def test_node_id_sanitizes_hostile_names() -> None:
    """Step names with punctuation collapse to safe Mermaid identifiers."""
    assert _node_id('a b', 'c.d-e') == 'a_b__c_d_e'
