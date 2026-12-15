###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file       #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Render static graphs as Mermaid flowcharts for development."""

import re

from aiida.engine.processes.graphs.ir import (
    BranchControl,
    Endpoint,
    GraphCall,
    GraphIR,
    GraphStep,
    LoopControl,
    OrderDependency,
    OutputTree,
    PythonBlock,
    Source,
)

__all__ = ('to_mermaid',)


def _node_id(*path: str) -> str:
    """Return a Mermaid-safe node id for a step path."""
    return re.sub(r'\W', '_', '__'.join(path))


def _label(text: str) -> str:
    """Quote a label for Mermaid, neutralizing quotes and edge syntax."""
    return text.replace('\\', '\\\\').replace('"', "'").replace('|', '/')


def _step_label(step: GraphStep, path: tuple[str, ...]) -> str:
    """Return the label of one step: its path, plus the source lines a Python block runs."""
    name = '/'.join(path)
    if not isinstance(step, PythonBlock) or step.source_lines is None:
        return name
    first, last = step.source_lines
    lines = f'line {first}' if first == last else f'lines {first}-{last}'
    return f'{name} ({lines})'


def _edge(source: str, target: str, label: str) -> str:
    """Return one flowchart edge, without a label for region inputs."""
    if label:
        return f'    {source} -->|{_label(label)}| {target}'
    return f'    {source} --> {target}'


def to_mermaid(spec: GraphIR) -> str:
    """Return the graph template as a Mermaid flowchart.

    Steps render flat with path-prefixed ids, so nested regions need no
    subgraph semantics: region inputs hang off their control step, and nested
    outputs render one node per leaf. Literal step inputs do not create
    dependencies, so they do not render. A Python block renders as one node
    labeled with the declaring-file lines of the graph body it runs.

    :param spec: the graph template to draw.
    :return: the flowchart source, pasteable into issues, reviews, and docs.
    """
    lines = ['flowchart TD']
    _render_body(spec, (), (), lines, set())
    return '\n'.join(lines) + '\n'


def _emit_node(node: str, name: str, lines: list[str], seen: set[str]) -> None:
    """Draw one input node once, skipping repeats from nested regions."""
    if node not in seen:
        lines.append('    ' + node + '{{' + _label(name) + '}}')
        seen.add(node)


def _render_body(
    spec: GraphIR, prefix: tuple[str, ...], labels: tuple[str, ...], lines: list[str], seen: set[str]
) -> None:
    """Draw one template level: inputs, steps, dependencies, and nested bodies."""
    for name in spec.input_names:
        _emit_node(_node_id(*prefix, 'in', name), name, lines, seen)
    for edge in spec.dependencies:
        if edge.source is Source.GRAPH_INPUT:
            source, target = edge.source_port, edge.target_port
            node = _node_id(*prefix, 'in', source)
            _emit_node(node, source, lines, seen)
            lines.append(_edge(node, _node_id(*prefix, f'step_{edge.target}'), target))
    for step in spec.steps:
        step_prefix = (*prefix, f'step_{step.id}')
        step_labels = (*labels, step.name)
        ident = _node_id(*step_prefix)
        name_label = _label(_step_label(step, step_labels))
        lines.append(f'    {ident}["{name_label}"]')
        if isinstance(step, BranchControl):
            if isinstance(predicate := step.predicate, Endpoint):
                if predicate.step is None:
                    source = _node_id(*prefix, 'in', predicate.port)
                    _emit_node(source, predicate.port, lines, seen)
                    label = 'condition'
                else:
                    source = _node_id(*prefix, f'step_{predicate.step}')
                    label = f'{predicate.port} -> condition'
                lines.append(_edge(source, ident, label))
            regions = (
                (step.body, step_prefix, step_labels),
                (step.otherwise, (*step_prefix, 'otherwise'), (*step_labels, 'otherwise')),
            )
            for region, region_prefix, region_labels in regions:
                for name in region.input_names:
                    region_node = _node_id(*region_prefix, 'in', name)
                    _emit_node(region_node, name, lines, seen)
                    lines.append(f'    {ident} --> {region_node}')
                _render_body(region, region_prefix, region_labels, lines, seen)
        elif isinstance(step, (GraphCall, LoopControl)):
            for name in step.body.input_names:
                region_node = _node_id(*step_prefix, 'in', name)
                _emit_node(region_node, name, lines, seen)
                lines.append(f'    {ident} --> {region_node}')
            _render_body(step.body, step_prefix, step_labels, lines, seen)
    for edge in spec.dependencies:
        if edge.source is Source.GRAPH_INPUT:
            continue
        lines.append(
            _edge(
                _node_id(*prefix, f'step_{edge.source}'),
                _node_id(*prefix, f'step_{edge.target}'),
                'after' if isinstance(edge, OrderDependency) else f'{edge.source_port} -> {edge.target_port}',
            )
        )
    if not prefix:
        for name, tree in spec.outputs.items():
            _render_output(tree, (name,), lines)


def _render_output(tree: OutputTree, path: tuple[str, ...], lines: list[str]) -> None:
    """Draw one output leaf, or each leaf of a nested mapping, at its declared path."""
    if isinstance(tree, dict):
        for field, child in tree.items():
            _render_output(child, (*path, field), lines)
        return
    output = _node_id('out', *path)
    lines.append(f'    {output}[/{_label(".".join(path))}/]')
    if tree.step is None:
        lines.append(_edge(_node_id('in', tree.port.split('.')[0]), output, tree.port))
    else:
        lines.append(_edge(_node_id(f'step_{tree.step}'), output, tree.port))
